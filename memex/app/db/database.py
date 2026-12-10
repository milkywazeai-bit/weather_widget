"""SQLite 연결과 테이블 생성.

- 시각 컬럼은 모두 같은 시간대의 ISO 8601 문자열이라 문자열 비교로 정렬·범위 검색이 된다.
- JSON 컬럼(media_paths, sub_tags 등)은 TEXT 로 저장하고 repository 에서 풀어 쓴다.
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from pathlib import Path

import aiosqlite

from app.constants import BASE_CATEGORIES

logger = logging.getLogger(__name__)

SCHEMA_VERSION = 5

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

-- v2: 카테고리를 코드 고정값 대신 DB 에서 관리 (AI 제안 + 사용자 승인으로 추가·병합)
CREATE TABLE IF NOT EXISTS categories (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    name        TEXT    NOT NULL UNIQUE,
    emoji       TEXT    NOT NULL,
    description TEXT    NOT NULL,           -- AI 분류 프롬프트에 들어가는 설명
    sort_order  INTEGER NOT NULL,
    is_active   INTEGER NOT NULL DEFAULT 1,
    is_base     INTEGER NOT NULL DEFAULT 0, -- 기획서 기본 7개
    merged_into TEXT,                       -- 병합되어 사라졌다면 어디로 합쳐졌는지 (과거 통계 추적용)
    created_at  TEXT    NOT NULL,
    updated_at  TEXT    NOT NULL
);

CREATE TABLE IF NOT EXISTS category_suggestions (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    kind           TEXT    NOT NULL,          -- add(새 카테고리) | merge(name 을 target 으로 합치기)
    name           TEXT    NOT NULL,
    target         TEXT,
    emoji          TEXT,
    description    TEXT,
    reason         TEXT    NOT NULL,
    match_tags     TEXT    NOT NULL DEFAULT '[]',
    sample_count   INTEGER NOT NULL DEFAULT 0,
    status         TEXT    NOT NULL DEFAULT 'pending',  -- pending | accepted | rejected
    bot_message_id INTEGER,
    moved_count    INTEGER,
    created_at     TEXT    NOT NULL,
    decided_at     TEXT
);
CREATE INDEX IF NOT EXISTS idx_suggestions_status ON category_suggestions(status);

-- v3: 앱 내부 상태 (예: 월간 카테고리 제안을 이번 달에 이미 했는지)
CREATE TABLE IF NOT EXISTS app_state (
    key        TEXT PRIMARY KEY,
    value      TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

-- v4: 구글 드라이브에 이미 올린 파일 (바뀐 것만 다시 올리기 위해)
CREATE TABLE IF NOT EXISTS backup_files (
    path        TEXT PRIMARY KEY,   -- 'media/2026/12/a.jpg', 'md/2026-12' 등
    remote_id   TEXT NOT NULL,      -- 드라이브 파일 id
    fingerprint TEXT NOT NULL,      -- 크기·내용 해시 (바뀌었는지 판단)
    uploaded_at TEXT NOT NULL
);

-- v5: 하루 일기 (하루 1편, 다시 쓰면 덮어씀)
CREATE TABLE IF NOT EXISTS diaries (
    day        TEXT PRIMARY KEY,    -- 'YYYY-MM-DD'
    title      TEXT NOT NULL,
    body       TEXT NOT NULL,       -- 줄바꿈으로 구분된 본문
    log_count  INTEGER NOT NULL,    -- 쓸 때의 기록 수 (늘었으면 다시 씀)
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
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
        await self._seed_categories()
        if version < SCHEMA_VERSION:
            # 추후 스키마 변경 시 여기서 버전별 ALTER TABLE 을 수행한다.
            # v1 → … → v5: 새 표(categories, app_state, backup_files, diaries 등)는 위 CREATE IF NOT EXISTS 와 기본값 채우기로 충분
            await self.conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
        await self.conn.commit()

    async def _seed_categories(self) -> None:
        """categories 표가 비어 있으면 기본 7개로 채운다."""
        async with self.conn.execute("SELECT COUNT(*) FROM categories") as cur:
            (count,) = await cur.fetchone()
        if count:
            return
        now = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
        await self.conn.executemany(
            """
            INSERT INTO categories (name, emoji, description, sort_order, is_active, is_base, created_at, updated_at)
            VALUES (?, ?, ?, ?, 1, 1, ?, ?)
            """,
            [(name, emoji, desc, i, now, now) for i, (name, emoji, desc) in enumerate(BASE_CATEGORIES)],
        )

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
