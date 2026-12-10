"""모든 SQL 은 이 파일에만 있다.

DB를 바꿀 때(PostgreSQL/Firestore 등) 이 클래스의 메서드만 같은 의미로 다시 구현하면 된다.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable, Iterable, Sequence
from contextlib import asynccontextmanager
from typing import Any
from zoneinfo import ZoneInfo

import aiosqlite

from app.constants import CATEGORIES, INPUT_TYPES, SOURCES, STATUS_FAILED, STATUS_PENDING, STATUS_PROCESSED
from app.db.database import Database
from app.db.models import LifeLog, LifeLogQuery, NewLifeLog, RawInput
from app.timeutil import now_iso

# PATCH·답장 수정으로 바꿀 수 있는 life_logs 필드
EDITABLE_FIELDS: frozenset[str] = frozenset(
    {
        "event_time",
        "category",
        "ai_summary",
        "sub_tags",
        "mood_score",
        "mood_label",
        "location",
        "people",
        "items",
        "amount",
        "extra_metadata",
    }
)
_JSON_LIST_FIELDS = {"media_paths", "sub_tags", "people", "items"}
_JSON_DICT_FIELDS = {"extra_metadata"}


def _dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False)


def _loads(text: str | None, default: Any) -> Any:
    if not text:
        return default
    try:
        value = json.loads(text)
    except json.JSONDecodeError:
        return default
    return value if isinstance(value, type(default)) else default


def _escape_like(text: str) -> str:
    return text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _check_category(category: str) -> None:
    if category not in CATEGORIES:
        raise ValueError(f"알 수 없는 카테고리: {category!r}")


class Repository:
    def __init__(self, db: Database, tz: ZoneInfo, clock: Callable[[], str] | None = None):
        self.db = db
        self.tz = tz
        self._clock = clock or (lambda: now_iso(tz))
        # 읽고-고치고-쓰는 작업이 비동기로 섞이지 않도록 쓰기 작업을 한 줄로 세운다
        self._write_lock = asyncio.Lock()

    @property
    def _conn(self) -> aiosqlite.Connection:
        return self.db.conn

    def now(self) -> str:
        return self._clock()

    @asynccontextmanager
    async def _transaction(self):
        async with self._write_lock:
            try:
                yield self._conn
            except BaseException:
                await self._conn.rollback()
                raise
            else:
                await self._conn.commit()

    # ── 변환 ────────────────────────────────────────

    @staticmethod
    def _to_raw(row: aiosqlite.Row) -> RawInput:
        data = dict(row)
        data["media_paths"] = _loads(data["media_paths"], [])
        data["extra_metadata"] = _loads(data["extra_metadata"], {})
        return RawInput.model_validate(data)

    @staticmethod
    def _to_log(row: aiosqlite.Row) -> LifeLog:
        data = dict(row)
        for key in _JSON_LIST_FIELDS:
            data[key] = _loads(data[key], [])
        for key in _JSON_DICT_FIELDS:
            data[key] = _loads(data[key], {})
        data["is_deleted"] = bool(data["is_deleted"])
        return LifeLog.model_validate(data)

    # ── raw_inputs ──────────────────────────────────

    async def create_raw_input(
        self,
        *,
        source: str,
        input_type: str,
        recorded_at: str,
        raw_text: str | None = None,
        media_paths: Sequence[str] = (),
        telegram_chat_id: int | None = None,
        telegram_message_id: int | None = None,
        media_group_id: str | None = None,
        extra_metadata: dict[str, Any] | None = None,
    ) -> RawInput:
        if source not in SOURCES:
            raise ValueError(f"알 수 없는 source: {source!r}")
        if input_type not in INPUT_TYPES:
            raise ValueError(f"알 수 없는 input_type: {input_type!r}")
        async with self._transaction() as conn:
            cur = await conn.execute(
                """
                INSERT INTO raw_inputs (source, input_type, raw_text, media_paths,
                    telegram_chat_id, telegram_message_id, media_group_id,
                    recorded_at, status, extra_metadata, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    source,
                    input_type,
                    raw_text,
                    _dumps(list(media_paths)),
                    telegram_chat_id,
                    telegram_message_id,
                    media_group_id,
                    recorded_at,
                    STATUS_PENDING,
                    _dumps(extra_metadata or {}),
                    self.now(),
                ),
            )
            raw_id = cur.lastrowid
        return await self.get_raw_input(raw_id)  # type: ignore[return-value]

    async def get_raw_input(self, raw_id: int) -> RawInput | None:
        async with self._conn.execute("SELECT * FROM raw_inputs WHERE id = ?", (raw_id,)) as cur:
            row = await cur.fetchone()
        return self._to_raw(row) if row else None

    async def get_raw_input_by_media_group(self, media_group_id: str) -> RawInput | None:
        async with self._conn.execute(
            "SELECT * FROM raw_inputs WHERE media_group_id = ? ORDER BY id LIMIT 1",
            (media_group_id,),
        ) as cur:
            row = await cur.fetchone()
        return self._to_raw(row) if row else None

    async def append_raw_media(
        self,
        raw_id: int,
        media_paths: Sequence[str],
        *,
        text: str | None = None,
        input_type: str | None = None,
        extra_metadata: dict[str, Any] | None = None,
    ) -> RawInput:
        """앨범 사진 추가: 미디어 경로를 이어 붙이고, 텍스트(캡션)·메타데이터를 합친다."""
        if input_type is not None and input_type not in INPUT_TYPES:
            raise ValueError(f"알 수 없는 input_type: {input_type!r}")
        async with self._transaction() as conn:
            async with conn.execute("SELECT * FROM raw_inputs WHERE id = ?", (raw_id,)) as cur:
                row = await cur.fetchone()
            if row is None:
                raise KeyError(f"raw_input {raw_id} 없음")
            raw = self._to_raw(row)
            paths = raw.media_paths + [p for p in media_paths if p not in raw.media_paths]
            texts = [t for t in (raw.raw_text, text) if t and t.strip()]
            merged_text = "\n".join(dict.fromkeys(texts)) or None  # 중복 캡션 제거
            meta = {**raw.extra_metadata, **(extra_metadata or {})}
            await conn.execute(
                """
                UPDATE raw_inputs
                SET media_paths = ?, raw_text = ?, input_type = ?, extra_metadata = ?, updated_at = ?
                WHERE id = ?
                """,
                (_dumps(paths), merged_text, input_type or raw.input_type, _dumps(meta), self.now(), raw_id),
            )
        return await self.get_raw_input(raw_id)  # type: ignore[return-value]

    async def set_raw_text(self, raw_id: int, raw_text: str | None) -> None:
        async with self._transaction() as conn:
            await conn.execute(
                "UPDATE raw_inputs SET raw_text = ?, updated_at = ? WHERE id = ?",
                (raw_text, self.now(), raw_id),
            )

    async def update_raw_metadata(self, raw_id: int, extra_metadata: dict[str, Any]) -> None:
        """extra_metadata 에 키를 덮어써서 합친다 (기존 다른 키는 유지)."""
        async with self._transaction() as conn:
            async with conn.execute("SELECT extra_metadata FROM raw_inputs WHERE id = ?", (raw_id,)) as cur:
                row = await cur.fetchone()
            if row is None:
                raise KeyError(f"raw_input {raw_id} 없음")
            merged = {**_loads(row[0], {}), **extra_metadata}
            await conn.execute(
                "UPDATE raw_inputs SET extra_metadata = ?, updated_at = ? WHERE id = ?",
                (_dumps(merged), self.now(), raw_id),
            )

    async def mark_raw_failed(self, raw_id: int, error_message: str) -> None:
        async with self._transaction() as conn:
            await conn.execute(
                "UPDATE raw_inputs SET status = ?, error_message = ?, updated_at = ? WHERE id = ?",
                (STATUS_FAILED, error_message[:2000], self.now(), raw_id),
            )

    async def mark_raw_pending(self, raw_id: int) -> None:
        async with self._transaction() as conn:
            await conn.execute(
                "UPDATE raw_inputs SET status = ?, error_message = NULL, updated_at = ? WHERE id = ?",
                (STATUS_PENDING, self.now(), raw_id),
            )

    async def list_raw_inputs(self, status: str, limit: int = 100) -> list[RawInput]:
        async with self._conn.execute(
            "SELECT * FROM raw_inputs WHERE status = ? ORDER BY id LIMIT ?", (status, limit)
        ) as cur:
            rows = await cur.fetchall()
        return [self._to_raw(r) for r in rows]

    async def all_raw_inputs(self) -> list[RawInput]:
        """내보내기용: 전체 원본 입력 (id 순)."""
        async with self._conn.execute("SELECT * FROM raw_inputs ORDER BY id") as cur:
            rows = await cur.fetchall()
        return [self._to_raw(r) for r in rows]

    # ── life_logs ───────────────────────────────────

    async def save_life_logs(
        self,
        raw_input_id: int,
        entries: Iterable[NewLifeLog],
        *,
        raw_text: str | None = None,
    ) -> list[LifeLog]:
        """AI 분류 결과 N건을 저장하고 원본을 processed 로 바꾼다. (전부 성공 or 전부 취소)

        같은 원본을 다시 처리(재시도)하는 경우를 위해, 이미 있던 이 원본의 기록은
        삭제 처리한 뒤 새 결과로 바꾼다.
        """
        entries = list(entries)
        if not entries:
            raise ValueError("저장할 기록이 없습니다 (최소 1건 필요)")
        for entry in entries:
            _check_category(entry.category)

        async with self._transaction() as conn:
            async with conn.execute("SELECT * FROM raw_inputs WHERE id = ?", (raw_input_id,)) as cur:
                row = await cur.fetchone()
            if row is None:
                raise KeyError(f"raw_input {raw_input_id} 없음")
            raw = self._to_raw(row)
            now = self.now()
            await conn.execute(
                "UPDATE life_logs SET is_deleted = 1, updated_at = ? WHERE raw_input_id = ? AND is_deleted = 0",
                (now, raw_input_id),
            )
            ids: list[int] = []
            for entry in entries:
                cur = await conn.execute(
                    """
                    INSERT INTO life_logs (raw_input_id, source, recorded_at, event_time, category,
                        ai_summary, sub_tags, mood_score, mood_label, location, people, items,
                        amount, extra_metadata, media_paths, created_at, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        raw_input_id,
                        raw.source,
                        raw.recorded_at,
                        entry.event_time,
                        entry.category,
                        entry.ai_summary,
                        _dumps(entry.sub_tags),
                        entry.mood_score,
                        entry.mood_label,
                        entry.location,
                        _dumps(entry.people),
                        _dumps(entry.items),
                        entry.amount,
                        _dumps(entry.extra_metadata),
                        _dumps(entry.media_paths),
                        now,
                        now,
                    ),
                )
                ids.append(cur.lastrowid)  # type: ignore[arg-type]
            await conn.execute(
                """
                UPDATE raw_inputs
                SET status = ?, error_message = NULL, raw_text = COALESCE(?, raw_text), updated_at = ?
                WHERE id = ?
                """,
                (STATUS_PROCESSED, raw_text, now, raw_input_id),
            )
        return await self._get_many(ids)

    async def _get_many(self, ids: Sequence[int]) -> list[LifeLog]:
        if not ids:
            return []
        marks = ",".join("?" * len(ids))
        async with self._conn.execute(
            f"SELECT * FROM life_logs WHERE id IN ({marks}) ORDER BY id", tuple(ids)
        ) as cur:
            rows = await cur.fetchall()
        return [self._to_log(r) for r in rows]

    async def get_life_log(self, log_id: int, *, include_deleted: bool = False) -> LifeLog | None:
        sql = "SELECT * FROM life_logs WHERE id = ?"
        if not include_deleted:
            sql += " AND is_deleted = 0"
        async with self._conn.execute(sql, (log_id,)) as cur:
            row = await cur.fetchone()
        return self._to_log(row) if row else None

    async def get_life_logs_by_raw_input(self, raw_input_id: int) -> list[LifeLog]:
        async with self._conn.execute(
            "SELECT * FROM life_logs WHERE raw_input_id = ? AND is_deleted = 0 ORDER BY id",
            (raw_input_id,),
        ) as cur:
            rows = await cur.fetchall()
        return [self._to_log(r) for r in rows]

    async def get_life_logs_by_bot_message(
        self, bot_message_id: int, *, include_deleted: bool = False
    ) -> list[LifeLog]:
        """봇 확인 메시지 1개에 묶인 기록들 (답장 수정·버튼용). 순서 = 메시지의 번호 순서."""
        sql = "SELECT * FROM life_logs WHERE bot_message_id = ?"
        if not include_deleted:
            sql += " AND is_deleted = 0"
        async with self._conn.execute(sql + " ORDER BY id", (bot_message_id,)) as cur:
            rows = await cur.fetchall()
        return [self._to_log(r) for r in rows]

    async def set_bot_message_id(self, log_ids: Sequence[int], bot_message_id: int) -> None:
        if not log_ids:
            return
        marks = ",".join("?" * len(log_ids))
        async with self._transaction() as conn:
            await conn.execute(
                f"UPDATE life_logs SET bot_message_id = ? WHERE id IN ({marks})",
                (bot_message_id, *log_ids),
            )

    async def update_life_log(self, log_id: int, **fields: Any) -> LifeLog | None:
        """지정한 필드만 수정. 삭제된 기록이나 없는 기록이면 None."""
        unknown = set(fields) - EDITABLE_FIELDS
        if unknown:
            raise ValueError(f"수정할 수 없는 필드: {sorted(unknown)}")
        if "category" in fields:
            _check_category(fields["category"])
        if not fields:
            return await self.get_life_log(log_id)

        sets, params = [], []
        for key, value in fields.items():
            if key in _JSON_LIST_FIELDS:
                value = _dumps(list(value or []))
            elif key in _JSON_DICT_FIELDS:
                value = _dumps(dict(value or {}))
            sets.append(f"{key} = ?")
            params.append(value)
        sets.append("updated_at = ?")
        params.append(self.now())

        async with self._transaction() as conn:
            cur = await conn.execute(
                f"UPDATE life_logs SET {', '.join(sets)} WHERE id = ? AND is_deleted = 0",
                (*params, log_id),
            )
            changed = cur.rowcount
        return await self.get_life_log(log_id) if changed else None

    async def soft_delete_life_log(self, log_id: int) -> bool:
        """is_deleted = 1 로 표시 (물리 삭제하지 않음). 실제로 바뀌었으면 True."""
        async with self._transaction() as conn:
            cur = await conn.execute(
                "UPDATE life_logs SET is_deleted = 1, updated_at = ? WHERE id = ? AND is_deleted = 0",
                (self.now(), log_id),
            )
            return cur.rowcount > 0

    async def restore_life_log(self, log_id: int) -> bool:
        """삭제 되돌리기 (is_deleted = 0). 실제로 바뀌었으면 True."""
        async with self._transaction() as conn:
            cur = await conn.execute(
                "UPDATE life_logs SET is_deleted = 0, updated_at = ? WHERE id = ? AND is_deleted = 1",
                (self.now(), log_id),
            )
            return cur.rowcount > 0

    # ── 조회 ────────────────────────────────────────

    @staticmethod
    def _where(q: LifeLogQuery) -> tuple[str, list[Any]]:
        clauses, params = [], []
        if not q.include_deleted:
            clauses.append("l.is_deleted = 0")
        if q.start:
            clauses.append("l.event_time >= ?")
            params.append(q.start)
        if q.end:
            clauses.append("l.event_time < ?")
            params.append(q.end)
        if q.category:
            clauses.append("l.category = ?")
            params.append(q.category)
        if q.keyword and q.keyword.strip():
            like = f"%{_escape_like(q.keyword.strip())}%"
            fields = ["l.ai_summary", "l.sub_tags", "l.location", "l.people", "l.items", "r.raw_text"]
            clauses.append("(" + " OR ".join(f"{f} LIKE ? ESCAPE '\\'" for f in fields) + ")")
            params.extend([like] * len(fields))
        where = " WHERE " + " AND ".join(clauses) if clauses else ""
        return where, params

    async def list_life_logs(self, q: LifeLogQuery | None = None) -> list[LifeLog]:
        q = q or LifeLogQuery()
        where, params = self._where(q)
        direction = "ASC" if q.order == "asc" else "DESC"
        sql = (
            "SELECT l.* FROM life_logs l JOIN raw_inputs r ON r.id = l.raw_input_id"
            f"{where} ORDER BY l.event_time {direction}, l.id {direction} LIMIT ? OFFSET ?"
        )
        async with self._conn.execute(sql, (*params, q.limit, q.offset)) as cur:
            rows = await cur.fetchall()
        return [self._to_log(r) for r in rows]

    async def count_life_logs(self, q: LifeLogQuery | None = None) -> int:
        q = q or LifeLogQuery()
        where, params = self._where(q)
        sql = f"SELECT COUNT(*) FROM life_logs l JOIN raw_inputs r ON r.id = l.raw_input_id{where}"
        async with self._conn.execute(sql, params) as cur:
            (count,) = await cur.fetchone()
        return count

    async def recent_life_logs(self, limit: int = 5) -> list[LifeLog]:
        """최근에 *저장된* 순서 (event_time 이 아니라 저장 순서)."""
        async with self._conn.execute(
            "SELECT * FROM life_logs WHERE is_deleted = 0 ORDER BY id DESC LIMIT ?", (limit,)
        ) as cur:
            rows = await cur.fetchall()
        return [self._to_log(r) for r in rows]

    async def search_life_logs(self, keyword: str, limit: int = 10) -> list[LifeLog]:
        return await self.list_life_logs(LifeLogQuery(keyword=keyword, limit=limit))

    async def all_life_logs(self) -> list[LifeLog]:
        """내보내기용: 삭제되지 않은 전체 기록, 시간순."""
        async with self._conn.execute(
            "SELECT * FROM life_logs WHERE is_deleted = 0 ORDER BY event_time, id"
        ) as cur:
            rows = await cur.fetchall()
        return [self._to_log(r) for r in rows]
