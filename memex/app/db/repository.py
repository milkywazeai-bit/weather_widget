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

from app.constants import FALLBACK_CATEGORY, INPUT_TYPES, SOURCES, STATUS_FAILED, STATUS_PENDING, STATUS_PROCESSED
from app.db.database import Database
from app.db.models import Category, CategorySuggestion, Diary, LifeLog, LifeLogQuery, NewLifeLog, RawInput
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


async def _check_categories(conn: aiosqlite.Connection, categories: Iterable[str]) -> None:
    """사용 중인(활성) 카테고리인지 DB 에서 확인."""
    async with conn.execute("SELECT name FROM categories WHERE is_active = 1") as cur:
        active = {row[0] for row in await cur.fetchall()}
    for category in categories:
        if category not in active:
            raise ValueError(f"알 수 없는 카테고리: {category!r}")



def _tag_set(tags: Any) -> set[str]:
    """태그 비교용 정규화: '#골프', ' 골프 ' → '골프'. 저장된 쪽(JSON 문자열)과 찾는 쪽 모두에 쓴다."""
    if isinstance(tags, str):
        tags = _loads(tags, [])
    return {t.strip().lstrip("#").strip() for t in tags or [] if isinstance(t, str) and t.strip().lstrip("#").strip()}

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

        async with self._transaction() as conn:
            await _check_categories(conn, (e.category for e in entries))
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
            if "category" in fields:
                await _check_categories(conn, [fields["category"]])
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

    async def day_counts(self, start: str, end: str) -> list[tuple[str, int]]:
        """[(YYYY-MM-DD, 건수)] — 웹 달력용. event_time 이 현지 시각 문자열이라 앞 10자가 날짜."""
        async with self._conn.execute(
            """SELECT substr(event_time, 1, 10) AS day, COUNT(*) FROM life_logs
               WHERE is_deleted = 0 AND event_time >= ? AND event_time < ? GROUP BY day ORDER BY day""",
            (start, end),
        ) as cur:
            return [(row[0], row[1]) for row in await cur.fetchall()]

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

    # ── categories ──────────────────────────────────

    @staticmethod
    def _to_category(row: aiosqlite.Row) -> Category:
        data = dict(row)
        data["is_active"] = bool(data["is_active"])
        data["is_base"] = bool(data["is_base"])
        return Category.model_validate(data)

    async def list_categories(self, *, include_inactive: bool = False) -> list[Category]:
        sql = "SELECT * FROM categories"
        if not include_inactive:
            sql += " WHERE is_active = 1"
        async with self._conn.execute(sql + " ORDER BY sort_order, id") as cur:
            rows = await cur.fetchall()
        return [self._to_category(r) for r in rows]

    async def get_category(self, name: str) -> Category | None:
        async with self._conn.execute("SELECT * FROM categories WHERE name = ?", (name,)) as cur:
            row = await cur.fetchone()
        return self._to_category(row) if row else None

    async def add_category(self, *, name: str, emoji: str, description: str) -> Category:
        """새 카테고리 추가. 예전에 병합돼 숨겨진 같은 이름이 있으면 다시 살린다."""
        name = name.strip()
        if not name:
            raise ValueError("카테고리 이름이 비어 있습니다")
        now = self.now()
        async with self._transaction() as conn:
            async with conn.execute("SELECT is_active FROM categories WHERE name = ?", (name,)) as cur:
                row = await cur.fetchone()
            async with conn.execute("SELECT COALESCE(MAX(sort_order), -1) + 1 FROM categories") as cur:
                (order,) = await cur.fetchone()
            if row is not None:
                if row[0]:
                    raise ValueError(f"이미 있는 카테고리입니다: {name}")
                await conn.execute(
                    """UPDATE categories SET is_active = 1, merged_into = NULL, emoji = ?, description = ?,
                       sort_order = ?, updated_at = ? WHERE name = ?""",
                    (emoji, description, order, now, name),
                )
            else:
                await conn.execute(
                    """INSERT INTO categories (name, emoji, description, sort_order, is_active, is_base,
                       created_at, updated_at) VALUES (?, ?, ?, ?, 1, 0, ?, ?)""",
                    (name, emoji, description, order, now, now),
                )
        return await self.get_category(name)  # type: ignore[return-value]

    async def _move_logs(
        self, conn: aiosqlite.Connection, rows: Iterable[aiosqlite.Row], to: str, reason: str, now: str
    ) -> int:
        """기록들의 카테고리를 옮기고, 원래 카테고리를 extra_metadata.category_history 에 남긴다."""
        moved = 0
        for row in rows:
            meta = _loads(row["extra_metadata"], {})
            history = meta.get("category_history")
            history = history if isinstance(history, list) else []
            history.append({"from": row["category"], "to": to, "at": now, "reason": reason})
            meta["category_history"] = history
            await conn.execute(
                "UPDATE life_logs SET category = ?, extra_metadata = ?, updated_at = ? WHERE id = ?",
                (to, _dumps(meta), now, row["id"]),
            )
            moved += 1
        return moved

    async def merge_category(self, source: str, target: str) -> int:
        """source 를 target 으로 합친다: source 기록을 전부 옮기고 source 는 숨긴다. 옮긴 건수를 돌려준다."""
        if source == target:
            raise ValueError("같은 카테고리로는 합칠 수 없습니다")
        if source == FALLBACK_CATEGORY:
            raise ValueError(f"'{FALLBACK_CATEGORY}' 는 합칠 수 없습니다 (분류 안전망)")
        now = self.now()
        async with self._transaction() as conn:
            async with conn.execute(
                "SELECT name, is_active FROM categories WHERE name IN (?, ?)", (source, target)
            ) as cur:
                found = {row[0]: bool(row[1]) for row in await cur.fetchall()}
            if not found.get(source):
                raise ValueError(f"사용 중인 카테고리가 아닙니다: {source}")
            if not found.get(target):
                raise ValueError(f"사용 중인 카테고리가 아닙니다: {target}")
            # 삭제된 기록도 함께 옮긴다 (되돌리기 했을 때 사라진 카테고리가 되지 않도록)
            async with conn.execute(
                "SELECT id, category, extra_metadata FROM life_logs WHERE category = ?", (source,)
            ) as cur:
                rows = await cur.fetchall()
            moved = await self._move_logs(conn, rows, target, f"병합: {source} → {target}", now)
            await conn.execute(
                "UPDATE categories SET is_active = 0, merged_into = ?, updated_at = ? WHERE name = ?",
                (target, now, source),
            )
            # 예전에 source 로 합쳐졌던 카테고리들도 target 을 가리키도록
            await conn.execute(
                "UPDATE categories SET merged_into = ?, updated_at = ? WHERE merged_into = ?", (target, now, source)
            )
        return moved

    async def move_logs_by_tags(self, tags: Sequence[str], to: str, *, since: str | None = None) -> int:
        """태그가 하나라도 겹치는 (삭제되지 않은) 기록을 to 카테고리로 옮긴다. AI 호출 없이 예측 가능하게."""
        wanted = _tag_set(tags)
        if not wanted:
            return 0
        now = self.now()
        async with self._transaction() as conn:
            await _check_categories(conn, [to])
            sql = "SELECT id, category, sub_tags, extra_metadata FROM life_logs WHERE is_deleted = 0 AND category != ?"
            params: list[Any] = [to]
            if since:
                sql += " AND event_time >= ?"
                params.append(since)
            async with conn.execute(sql, params) as cur:
                rows = [r for r in await cur.fetchall() if wanted & _tag_set(r["sub_tags"])]
            return await self._move_logs(conn, rows, to, f"새 카테고리 '{to}' 로 이동", now)

    async def category_counts(self, *, since: str | None = None) -> dict[str, int]:
        sql = "SELECT category, COUNT(*) FROM life_logs WHERE is_deleted = 0"
        params: list[Any] = []
        if since:
            sql += " AND event_time >= ?"
            params.append(since)
        async with self._conn.execute(sql + " GROUP BY category", params) as cur:
            return {row[0]: row[1] for row in await cur.fetchall()}

    async def tag_stats(self, *, since: str | None = None) -> list[tuple[str, str, int]]:
        """(태그, 카테고리, 건수) — 많이 쓰인 순. AI 카테고리 제안의 입력 자료."""
        sql = "SELECT category, sub_tags FROM life_logs WHERE is_deleted = 0"
        params: list[Any] = []
        if since:
            sql += " AND event_time >= ?"
            params.append(since)
        counts: dict[tuple[str, str], int] = {}
        async with self._conn.execute(sql, params) as cur:
            for row in await cur.fetchall():
                for tag in _tag_set(row["sub_tags"]):
                    counts[(tag, row["category"])] = counts.get((tag, row["category"]), 0) + 1
        return sorted(((t, c, n) for (t, c), n in counts.items()), key=lambda x: (-x[2], x[0]))

    async def count_logs_with_tags(self, tags: Sequence[str], *, since: str | None = None) -> int:
        wanted = _tag_set(tags)
        sql = "SELECT sub_tags FROM life_logs WHERE is_deleted = 0"
        params: list[Any] = []
        if since:
            sql += " AND event_time >= ?"
            params.append(since)
        async with self._conn.execute(sql, params) as cur:
            return sum(1 for row in await cur.fetchall() if wanted & _tag_set(row["sub_tags"]))

    # ── category_suggestions ────────────────────────

    @staticmethod
    def _to_suggestion(row: aiosqlite.Row) -> CategorySuggestion:
        data = dict(row)
        data["match_tags"] = _loads(data["match_tags"], [])
        return CategorySuggestion.model_validate(data)

    async def add_suggestion(
        self,
        *,
        kind: str,
        name: str,
        reason: str,
        target: str | None = None,
        emoji: str | None = None,
        description: str | None = None,
        match_tags: Sequence[str] = (),
        sample_count: int = 0,
    ) -> CategorySuggestion:
        if kind not in ("add", "merge"):
            raise ValueError(f"알 수 없는 제안 종류: {kind!r}")
        async with self._transaction() as conn:
            cur = await conn.execute(
                """INSERT INTO category_suggestions (kind, name, target, emoji, description, reason, match_tags,
                   sample_count, status, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?)""",
                (kind, name, target, emoji, description, reason, _dumps(list(match_tags)), sample_count, self.now()),
            )
            sid = cur.lastrowid
        return await self.get_suggestion(sid)  # type: ignore[arg-type,return-value]

    async def get_suggestion(self, suggestion_id: int) -> CategorySuggestion | None:
        async with self._conn.execute("SELECT * FROM category_suggestions WHERE id = ?", (suggestion_id,)) as cur:
            row = await cur.fetchone()
        return self._to_suggestion(row) if row else None

    async def list_suggestions(self, status: str | None = None) -> list[CategorySuggestion]:
        sql, params = "SELECT * FROM category_suggestions", []
        if status:
            sql += " WHERE status = ?"
            params.append(status)
        async with self._conn.execute(sql + " ORDER BY id", params) as cur:
            return [self._to_suggestion(r) for r in await cur.fetchall()]

    async def set_suggestion_message(self, suggestion_id: int, bot_message_id: int) -> None:
        async with self._transaction() as conn:
            await conn.execute(
                "UPDATE category_suggestions SET bot_message_id = ? WHERE id = ?", (bot_message_id, suggestion_id)
            )

    async def decide_suggestion(
        self, suggestion_id: int, status: str, *, moved_count: int | None = None
    ) -> bool:
        """pending 인 제안만 accepted/rejected 로 바꾼다. 실제로 바뀌었으면 True (중복 클릭 방지)."""
        if status not in ("accepted", "rejected"):
            raise ValueError(status)
        async with self._transaction() as conn:
            cur = await conn.execute(
                """UPDATE category_suggestions SET status = ?, moved_count = ?, decided_at = ?
                   WHERE id = ? AND status = 'pending'""",
                (status, moved_count, self.now(), suggestion_id),
            )
            return cur.rowcount > 0

    async def set_suggestion_moved(self, suggestion_id: int, moved_count: int) -> None:
        async with self._transaction() as conn:
            await conn.execute(
                "UPDATE category_suggestions SET moved_count = ? WHERE id = ?", (moved_count, suggestion_id)
            )

    # ── app_state (내부 상태 값) ────────────────

    async def get_state(self, key: str) -> str | None:
        async with self._conn.execute("SELECT value FROM app_state WHERE key = ?", (key,)) as cur:
            row = await cur.fetchone()
        return row[0] if row else None

    async def set_state(self, key: str, value: str) -> None:
        async with self._transaction() as conn:
            await conn.execute(
                """INSERT INTO app_state (key, value, updated_at) VALUES (?, ?, ?)
                   ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at""",
                (key, value, self.now()),
            )

    # ── backup_files (드라이브에 올린 파일) ─────

    async def get_backup_files(self, prefix: str = "") -> dict[str, tuple[str, str]]:
        """{path: (remote_id, fingerprint)}"""
        async with self._conn.execute(
            "SELECT path, remote_id, fingerprint FROM backup_files WHERE path LIKE ? ESCAPE '\\'",
            (prefix.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%",),
        ) as cur:
            return {row[0]: (row[1], row[2]) for row in await cur.fetchall()}

    async def set_backup_file(self, path: str, remote_id: str, fingerprint: str) -> None:
        async with self._transaction() as conn:
            await conn.execute(
                """INSERT INTO backup_files (path, remote_id, fingerprint, uploaded_at) VALUES (?, ?, ?, ?)
                   ON CONFLICT(path) DO UPDATE SET remote_id = excluded.remote_id,
                   fingerprint = excluded.fingerprint, uploaded_at = excluded.uploaded_at""",
                (path, remote_id, fingerprint, self.now()),
            )

    async def clear_backup_files(self) -> None:
        """다른 구글 계정으로 다시 연결했을 때: 전부 새로 올리도록."""
        async with self._transaction() as conn:
            await conn.execute("DELETE FROM backup_files")

    # ── diaries (하루 일기) ─────────────────────

    async def get_diary(self, day: str) -> Diary | None:
        async with self._conn.execute(
            "SELECT day, title, body, log_count, created_at, updated_at FROM diaries WHERE day = ?", (day,)
        ) as cur:
            row = await cur.fetchone()
        if row is None:
            return None
        return Diary(day=row[0], title=row[1], body=row[2], log_count=row[3], created_at=row[4], updated_at=row[5])

    async def save_diary(self, day: str, *, title: str, body: str, log_count: int) -> Diary:
        now = self.now()
        async with self._transaction() as conn:
            await conn.execute(
                """INSERT INTO diaries (day, title, body, log_count, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?)
                   ON CONFLICT(day) DO UPDATE SET title = excluded.title, body = excluded.body,
                   log_count = excluded.log_count, updated_at = excluded.updated_at""",
                (day, title, body, log_count, now, now),
            )
        diary = await self.get_diary(day)
        assert diary is not None
        return diary

    async def diary_days(self, start: str, end: str) -> list[str]:
        """start <= day <= end 인 일기 날짜 (YYYY-MM-DD)."""
        async with self._conn.execute(
            "SELECT day FROM diaries WHERE day >= ? AND day <= ? ORDER BY day", (start, end)
        ) as cur:
            return [row[0] for row in await cur.fetchall()]
