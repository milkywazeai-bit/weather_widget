"""Gemini Structured Output 스키마.

이 모델들은 Gemini 에게 "이 모양의 JSON 으로만 답하라"고 강제하는 용도다
(``response_schema``). 실제 응답 해석은 ``app/services/ai_parser.py`` 가
더 너그럽게(형식이 조금 틀려도 기록을 살리는 방향으로) 처리한다.

주의: Gemini 스키마는 지원하는 JSON Schema 기능이 제한적이라
최소/최대 길이 같은 제약은 넣지 않고, 설명(description)과 후처리로 보완한다.
"""

from __future__ import annotations

from dataclasses import dataclass
from functools import lru_cache
from typing import Literal

from pydantic import BaseModel, Field, create_model



class AIEntry(BaseModel):
    event_time: str = Field(
        description="실제 사건 발생 시각. ISO 8601, 반드시 +09:00 포함 (예: 2026-12-10T12:15:00+09:00)"
    )
    category: str = Field(description="카테고리 목록 중 하나")
    ai_summary: str = Field(description="연대기에 표시할 1~2문장의 자연스러운 한국어 요약")
    sub_tags: list[str] = Field(description="한국어 태그 3~6개. 구체 명사 + 상위 범주 (예: 칼국수, 면류, 한식). # 없이")
    mood_score: int | None = Field(description="감정 1(매우 나쁨)~5(매우 좋음). 감정 단서가 없으면 null")
    mood_label: str | None = Field(description="감정 한 단어 (평온, 피곤, 뿌듯함, 스트레스, 즐거움 등). 단서 없으면 null")
    location: str | None = Field(description="장소·상호·지역명. 입력에 드러난 경우만, 없으면 null")
    people: list[str] = Field(description="함께한 인물/관계 (예: 아내, 팀원). 없으면 빈 배열")
    items: list[str] = Field(description="먹은 음식, 산 물건, 운동 종목, 감상한 작품명 등. 없으면 빈 배열")
    amount: int | None = Field(description="명시된 지출 금액(원, 정수). 없으면 null")


class AIAnalysis(BaseModel):
    raw_transcript: str | None = Field(
        description="음성이 있으면 전체 한국어 받아쓰기 원문. 음성이 없으면 null"
    )
    entries: list[AIEntry] = Field(description="추출한 사건 목록. 최소 1개. 성격이 다른 사건은 반드시 분리")


class AIEditTarget(BaseModel):
    index: int = Field(description="수정할 기록의 번호 (1부터 시작)")
    entry: AIEntry = Field(description="수정 지시를 반영한 기록 전체. 지시와 무관한 필드는 현재 값을 그대로 복사")


class AIEditResult(BaseModel):
    edits: list[AIEditTarget] = Field(description="수정할 기록들. 수정할 것이 없으면 빈 배열")
    reply: str = Field(description="사용자에게 보낼 짧은 한국어 확인 문장 (예: 아침 식사로 바꿨어요)")


class AIDailySummary(BaseModel):
    lines: list[str] = Field(description="하루 회고 정확히 3줄. 각 줄은 자연스러운 한국어 한 문장")


class AIDiary(BaseModel):
    focus: list[str] = Field(description="일기의 중심으로 고른 기록 1~2개 (짧은 설명). 일기는 이것만으로 쓴다")
    title: str = Field(description="일기 제목. 그날의 한 장면을 담은 짧은 구절 (15자 이내)")
    paragraphs: list[str] = Field(description="일기 본문 2~3개 문단. 각 문단은 같은 흐름의 2~3문장, 전체 6~8문장")


class AICategorySuggestion(BaseModel):
    kind: Literal["add", "merge"] = Field(description="add=새 카테고리 만들기, merge=잘 안 쓰는 카테고리를 다른 곳에 합치기")
    name: str = Field(description="add: 새 카테고리 이름(짧은 한국어, 예: 골프). merge: 합쳐서 없앨 기존 카테고리 이름")
    target: str | None = Field(description="merge 일 때 합쳐질 기존 카테고리 이름. add 이면 null")
    emoji: str | None = Field(description="add 일 때 대표 이모지 1개. merge 이면 null")
    description: str | None = Field(description="add 일 때 분류 기준 설명 (예: 라운딩, 스크린골프, 연습장). merge 이면 null")
    reason: str = Field(description="사용자에게 보여줄 제안 이유 한 문장 (근거 숫자 포함)")
    match_tags: list[str] = Field(description="add 일 때 이 카테고리로 옮길 과거 기록을 찾을 태그들 (통계에 있는 태그 그대로). merge 이면 빈 배열")


class AICategorySuggestions(BaseModel):
    suggestions: list[AICategorySuggestion] = Field(description="제안 목록. 확실한 것만, 없으면 빈 배열")


# ── 카테고리 목록에 맞춘 스키마 ─────────────────
# 카테고리는 사용자 승인으로 늘거나 줄기 때문에, 그때그때 목록으로 "이 중 하나만" 을 강제한다.


@dataclass(frozen=True)
class AISchemas:
    analysis: type[BaseModel]
    edit: type[BaseModel]


@lru_cache(maxsize=16)
def schemas_for(categories: tuple[str, ...]) -> AISchemas:
    category_type = Literal[categories]  # type: ignore[valid-type]
    entry = create_model(
        "AIEntry",
        __base__=AIEntry,
        category=(category_type, Field(description=f"다음 중 하나: {', '.join(categories)}")),
    )
    target = create_model(
        "AIEditTarget",
        __base__=AIEditTarget,
        entry=(entry, Field(description="수정 지시를 반영한 기록 전체. 지시와 무관한 필드는 현재 값을 그대로 복사")),
    )
    analysis = create_model(
        "AIAnalysis",
        __base__=AIAnalysis,
        entries=(list[entry], Field(description="추출한 사건 목록. 최소 1개. 성격이 다른 사건은 반드시 분리")),
    )
    edit = create_model(
        "AIEditResult",
        __base__=AIEditResult,
        edits=(list[target], Field(description="수정할 기록들. 수정할 것이 없으면 빈 배열")),
    )
    return AISchemas(analysis=analysis, edit=edit)
