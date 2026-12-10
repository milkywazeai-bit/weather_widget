"""DB 레코드를 다른 계층(서비스·봇·API)에 넘길 때 쓰는 모델.

다른 계층은 SQL 행(row)을 직접 다루지 않고 이 모델만 본다.
그래서 나중에 DB를 PostgreSQL/Firestore 로 바꿔도 이 모델은 그대로 유지된다.
JSON 문자열 컬럼은 여기서 list/dict 로 풀려 있다.
"""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, Field


class RawInput(BaseModel):
    """원본 입력 (Save-First 로 AI 호출 전에 먼저 저장)."""

    id: int
    source: str
    input_type: str
    raw_text: str | None = None
    media_paths: list[str] = Field(default_factory=list)
    telegram_chat_id: int | None = None
    telegram_message_id: int | None = None
    media_group_id: str | None = None
    recorded_at: str
    status: str
    error_message: str | None = None
    extra_metadata: dict[str, Any] = Field(default_factory=dict)
    updated_at: str


class NewLifeLog(BaseModel):
    """AI 분류 결과 1건 → life_logs 에 넣을 값. (id·시각 등은 저장소가 채움)"""

    event_time: str
    category: str
    ai_summary: str
    sub_tags: list[str] = Field(default_factory=list)
    mood_score: int | None = None
    mood_label: str | None = None
    location: str | None = None
    people: list[str] = Field(default_factory=list)
    items: list[str] = Field(default_factory=list)
    amount: int | None = None
    extra_metadata: dict[str, Any] = Field(default_factory=dict)
    media_paths: list[str] = Field(default_factory=list)


class LifeLog(NewLifeLog):
    """연대기 기록 1건."""

    id: int
    raw_input_id: int
    source: str
    recorded_at: str
    bot_message_id: int | None = None
    is_deleted: bool = False
    created_at: str
    updated_at: str


class LifeLogQuery(BaseModel):
    """기록 목록 조회 조건."""

    start: str | None = None  # event_time >= start (ISO)
    end: str | None = None  # event_time < end (ISO)
    category: str | None = None
    keyword: str | None = None
    include_deleted: bool = False
    order: str = "desc"  # event_time 기준 "desc"(최신순) | "asc"
    limit: int = Field(default=50, ge=1, le=1000)
    offset: int = Field(default=0, ge=0)


class Category(BaseModel):
    id: int
    name: str
    emoji: str
    description: str
    sort_order: int
    is_active: bool = True
    is_base: bool = False
    merged_into: str | None = None
    created_at: str | None = None


class Diary(BaseModel):
    """하루 일기 1편."""

    day: str  # YYYY-MM-DD
    title: str
    body: str
    log_count: int
    created_at: str
    updated_at: str

    @property
    def paragraphs(self) -> list[str]:
        """문단 목록. 빈 줄로 나뉘어 있고, 예전 일기(빈 줄 없음)는 한 줄을 한 문단으로."""
        import re

        if re.search(r"\n\s*\n", self.body):
            parts = re.split(r"\n\s*\n", self.body)
            return [" ".join(p.split()) for p in parts if p.strip()]
        return [line.strip() for line in self.body.splitlines() if line.strip()]


class CategorySuggestion(BaseModel):
    id: int
    kind: str  # add | merge
    name: str
    target: str | None = None
    emoji: str | None = None
    description: str | None = None
    reason: str
    match_tags: list[str] = Field(default_factory=list)
    sample_count: int = 0
    status: str = "pending"
    bot_message_id: int | None = None
    moved_count: int | None = None
    created_at: str
    decided_at: str | None = None
