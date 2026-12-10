"""REST API 요청·응답 모델."""

from __future__ import annotations

from datetime import date as Date
from typing import Any, Literal

from pydantic import BaseModel, Field

from app.db.models import Diary, LifeLog

ApiSource = Literal["widget", "shortcut", "wearable", "web"]


class LogCreateJSON(BaseModel):
    """``POST /api/v1/logs`` (application/json)."""

    text: str | None = Field(default=None, description="기록할 글")
    source: ApiSource = "web"
    input_type: Literal["text", "routine"] = "text"
    routine: str | None = Field(default=None, description="등록된 루틴 버튼 글자 (예: ☕ 모닝커피). 주면 text 대신 이 루틴을 기록")
    recorded_at: str | None = Field(default=None, description="보낸 시각 (ISO 8601). 생략 시 서버 시각")
    metadata: dict[str, Any] | None = Field(default=None, description="웨어러블 수치 등 원본 그대로 보관할 값")
    wait: bool = Field(default=False, description="true 면 AI 분류가 끝날 때까지 기다렸다가 결과를 돌려줌")


class LogCreateResponse(BaseModel):
    raw_input_id: int
    status: str  # pending | processed | failed
    message: str  # 사람이 읽는 한국어 결과 (단축어 알림에 그대로 띄우기 좋음)
    logs: list[LifeLog] = Field(default_factory=list)
    error: str | None = None


class LogListResponse(BaseModel):
    items: list[LifeLog]
    total: int
    page: int
    size: int


class LogPatch(BaseModel):
    """``PATCH /api/v1/logs/{id}`` — 보낸 필드만 바뀐다."""

    category: str | None = None
    ai_summary: str | None = None
    sub_tags: list[str] | None = None
    event_time: str | None = None
    mood_score: int | None = Field(default=None, ge=1, le=5)
    mood_label: str | None = None
    location: str | None = None
    people: list[str] | None = None
    items: list[str] | None = None
    amount: int | None = Field(default=None, ge=0)


class DailySummaryRequest(BaseModel):
    date: Date | None = Field(default=None, description="YYYY-MM-DD. 생략 시 오늘")


class DailySummaryResponse(BaseModel):
    date: Date
    lines: list[str]
    logs: list[LifeLog]
    message: str


class RoutineOut(BaseModel):
    label: str
    text: str
    category: str | None = None


class InputStatus(BaseModel):
    """아직 연대기에 안 들어간 원본 (분류 중 · 실패)."""

    id: int
    source: str
    input_type: str
    raw_text: str | None = None
    media_paths: list[str]
    recorded_at: str
    status: str
    error_message: str | None = None


class InputsResponse(BaseModel):
    pending: list[InputStatus]
    failed: list[InputStatus]


class DayCount(BaseModel):
    date: Date
    count: int


class DiaryResponse(BaseModel):
    date: Date
    diary: Diary | None = Field(description="저장된 일기. 아직 없으면 null")
    log_count: int = Field(description="이 날의 현재 기록 수")
    stale: bool = Field(default=False, description="일기를 쓴 뒤 기록이 바뀌어 다시 쓸 수 있음")
