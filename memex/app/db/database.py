"""SQLite 연결과 테이블 생성.

- 시각 컬럼은 모두 같은 시간대의 ISO 8601 문자열이라 문자열 비교로 정렬·범위 검색이 된다.
- JSON 컬럼(media_paths, sub_tags 등)은 TEXT 로 저장하고 repository 에서 풀어 쓴다.
"""

from __future__ import annotations

import logging
from pathlib import Path

import aiosqlite

logger = logging.getLogger(__name__)

SCHEMA_VERSION = 1

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS raw_inputs (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    source              TEXT    NOT NULL,
    input_type          TEXT    NOT NULL,
    raw_text            TEXT,
    media_paths         TEXT    NOT NULL DEFAULT '[]',
    telegram_chat_id    INTEGER,
    telegram_message_id INTEGER,
    media_group_id      TEXT,
    recorded_at         TEXT    NOT NULL,
    status              TEXT    NOT NULL DEFAULT 'pending',
    error_message       TEXT,
    extra_metadata      TEXT    NOT NULL DEFAULT '{}',
    updated_at          TEXT    NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_raw_status      ON raw_inputs(status);
CREATE INDEX IF NOT EXISTS idx_raw_media_group ON raw_inputs(media_group_id);

CREATE TABLE IF NOT EXISTS life_logs (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    raw_input_id   INTEGER NOT NULL REFERENCES raw_inputs(id),
    source         TEXT    NOT NULL,
    recorded_at    TEXT    NOT NULL,
    event_time     TEXT    NOT NULL,
    category       TEXT    NOT NULL,
    ai_summary     TEXT    NOT NULL,
    sub_tags       TEXT    NOT NULL DEFAULT '[]',
    mood_score     INTEGER CHECK (mood_score IS NULL OR mood_score BETWEEN 1 AND 5),
    mood_label     TEXT,
    location       TEXT,
    people         TEXT    NOT NULL DEFAULT '[]',
    items          TEXT    NOT NULL DEFAULT '[]',
    amount         INTEGER,
    extra_metadata TEXT    NOT NULL DEFAULT '{}',
    media_paths    TEXT    NOT NULL DEFAULT '[]',
    bot_message_id INTEGER,
    is_deleted     INTEGER NOT NULL DEFAULT 0,
    created_at     TEXT    NOT NULL,
    updated_at     TEXT    NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_logs_event_time  ON life_logs(is_deleted, event_time);
CREATE INDEX IF NOT EXISTS idx_logs_raw_input   ON life_logs(raw_input_id);
CREATE INDEX IF NOT EXISTS idx_logs_bot_message ON life_logs(bot_message_id);
"""


class Database:
    """SQLite 연결 1개를 앱 전체가 공유한다 (개인용이라 충분)."""

    def __init__(self, path: Path):
        self.path = Path(path)
        self._conn: aiosqlite.Connection | None = None

    @property
    def conn(self) -> aiosqlite.Connection:
        if self._conn is None:
            raise RuntimeError("DB가 아직 열리지 않았습니다. connect() 를 먼저 호출하세요.")
        return self._conn

    async def connect(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        conn = await aiosqlite.connect(self.path)
        conn.row_factory = aiosqlite.Row
        await conn.execute("PRAGMA foreign_keys = ON")
        await conn.execute("PRAGMA journal_mode = WAL")  # 읽기·쓰기 동시 처리, 충돌에 강함
        await conn.execute("PRAGMA synchronous = NORMAL")
        await conn.execute("PRAGMA busy_timeout = 5000")
        self._conn = conn
        await self._init_schema()

    async def _init_schema(self) -> None:
        await self.conn.executescript(SCHEMA_SQL)
        async with self.conn.execute("PRAGMA user_version") as cur:
            (version,) = await cur.fetchone()
        if version < SCHEMA_VERSION:
            # 추후 스키마 변경 시 여기서 버전별 ALTER TABLE 을 수행한다.
            await self.conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
        await self.conn.commit()

    async def close(self) -> None:
        if self._conn is not None:
            await self._conn.close()
            self._conn = None

    async def backup_to(self, dest: Path) -> Path:
        """실행 중에도 안전한 DB 사본 생성 (SQLite 온라인 백업 API).

        단순 파일 복사는 쓰기 도중이면 깨진 사본이 될 수 있으므로 반드시 이 함수를 쓴다.
        """
        dest = Path(dest)
        dest.parent.mkdir(parents=True, exist_ok=True)
        tmp = dest.with_suffix(dest.suffix + ".tmp")
        tmp.unlink(missing_ok=True)
        async with aiosqlite.connect(tmp) as target:
            await self.conn.backup(target)
        tmp.replace(dest)
        return dest
