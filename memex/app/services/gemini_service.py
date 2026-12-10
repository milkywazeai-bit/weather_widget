"""google-genai 기반 AI 서비스: ①분류 ②답장 수정 ③하루 3줄 회고.

- 구버전 ``google-generativeai`` 가 아니라 ``google-genai`` (``from google import genai``) 를 쓴다.
- 모든 호출은 Pydantic 스키마 기반 Structured Output (``response_schema``).
- 음성(.ogg)은 변환 없이 ``audio/ogg`` 그대로 보낸다.
- 일시적 HTTP 오류(429/5xx)는 SDK 재시도 옵션이, 형식이 깨진 응답은 이 모듈이 한 번 더 시도한다.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import date
from typing import Any, TypeVar
from zoneinfo import ZoneInfo

from google import genai
from google.genai import errors as genai_errors
from google.genai import types
from pydantic import BaseModel

from app.db.models import LifeLog
from app.schemas import AICategorySuggestions, AIDailySummary, AIDiary, schemas_for
from app.services import prompts
from app.services.categories import CategoryRegistry
from app.services.ai_parser import (
    AIResponseError,
    ParsedAnalysis,
    ParsedDiary,
    ParsedEdit,
    ParsedSuggestion,
    parse_analysis,
    parse_category_suggestions,
    parse_daily_summary,
    parse_diary,
    parse_edit,
)
from app.timeutil import normalize_iso

logger = logging.getLogger(__name__)

T = TypeVar("T")

RETRY_STATUS_CODES = [408, 429, 500, 502, 503, 504]


class AIError(Exception):
    """AI 처리 실패. 메시지는 사용자에게 그대로 보여줄 수 있는 한국어."""


@dataclass
class MediaPart:
    data: bytes
    mime_type: str

    @property
    def is_image(self) -> bool:
        return self.mime_type.startswith("image/")

    @property
    def is_audio(self) -> bool:
        return self.mime_type.startswith("audio/")


@dataclass
class AnalysisRequest:
    recorded_at: str
    input_type: str
    text: str | None = None
    media: list[MediaPart] = field(default_factory=list)
    photo_taken_at: str | None = None  # 사진 파일 정보(EXIF)의 촬영 시각. GPS 는 절대 넣지 않는다


def create_client(api_key: str, *, timeout_seconds: int = 120) -> genai.Client:
    return genai.Client(
        api_key=api_key,
        http_options=types.HttpOptions(
            timeout=timeout_seconds * 1000,
            retry_options=types.HttpRetryOptions(attempts=3, http_status_codes=RETRY_STATUS_CODES),
        ),
    )


def _response_text(response: Any) -> str | None:
    try:
        text = response.text
    except Exception:  # 안전 필터 차단 등으로 text 접근이 실패하는 경우
        text = None
    if text:
        return text
    parsed = getattr(response, "parsed", None)
    if isinstance(parsed, BaseModel):
        return parsed.model_dump_json()
    return None


def _api_error_message(exc: Exception) -> str:
    """Gemini 오류 코드 → 사용자가 할 일을 알 수 있는 한국어."""
    code = getattr(exc, "code", None)
    text = str(exc).lower()
    if code == 402 or "prepayment" in text or "billing" in text:
        return "Gemini 선불 크레딧이 없어요. AI Studio(aistudio.google.com)에서 충전한 뒤 /retry 해 주세요."
    if code in (401, 403) or "api key" in text:
        return "Gemini API 키가 올바르지 않거나 권한이 없어요. GEMINI_API_KEY 를 확인해 주세요."
    if code == 429:
        return "Gemini 사용량 한도에 걸렸어요. 잠시 뒤 /retry 해 주세요."
    if code == 404:
        return "설정한 Gemini 모델을 찾을 수 없어요. GEMINI_MODEL 을 확인해 주세요."
    return f"AI 서버 오류가 발생했어요 (코드 {code or '?'})."


class GeminiService:
    def __init__(
        self,
        client: Any,
        *,
        model: str,
        tz: ZoneInfo,
        parse_attempts: int = 2,
        categories: CategoryRegistry | None = None,
    ):
        self._client = client
        self.model = model
        self.tz = tz
        self.parse_attempts = max(1, parse_attempts)
        # 사용 중인 카테고리 목록 (승인으로 바뀌면 다음 호출부터 자동 반영)
        self.categories = categories or CategoryRegistry.static_base()

    def _schemas(self):
        return schemas_for(tuple(self.categories.names))

    async def _generate(
        self,
        *,
        contents: list[Any],
        system_instruction: str,
        schema: type[BaseModel],
        temperature: float,
        parse: Callable[[str | None], T],
    ) -> T:
        config = types.GenerateContentConfig(
            system_instruction=system_instruction,
            response_mime_type="application/json",
            response_schema=schema,
            temperature=temperature,
        )
        last_error: Exception | None = None
        for attempt in range(1, self.parse_attempts + 1):
            try:
                response = await self._client.aio.models.generate_content(
                    model=self.model, contents=contents, config=config
                )
            except genai_errors.APIError as exc:
                logger.warning("Gemini API 오류 (code=%s): %s", getattr(exc, "code", "?"), exc)
                raise AIError(_api_error_message(exc)) from exc
            except Exception as exc:  # 네트워크 끊김, 시간 초과 등
                logger.warning("Gemini 호출 실패: %r", exc)
                raise AIError("AI 서버에 연결하지 못했어요.") from exc
            try:
                return parse(_response_text(response))
            except AIResponseError as exc:
                last_error = exc
                logger.warning("AI 응답 해석 실패 (%d/%d): %s", attempt, self.parse_attempts, exc)
        raise AIError(f"AI 응답을 이해하지 못했어요: {last_error}")

    # ── ① 분류 ──────────────────────────────────

    async def analyze(self, req: AnalysisRequest) -> ParsedAnalysis:
        # 촬영 시각이 해석 불가능하면 없는 것으로 취급
        photo_time = normalize_iso(req.photo_taken_at, self.tz, "") or None
        base_time = photo_time or req.recorded_at
        prompt = prompts.build_analysis_prompt(
            recorded_at=req.recorded_at,
            tz=self.tz,
            input_type=req.input_type,
            text=req.text,
            image_count=sum(m.is_image for m in req.media),
            audio_count=sum(m.is_audio for m in req.media),
            photo_taken_at=photo_time,
        )
        contents: list[Any] = [prompt]
        contents.extend(types.Part.from_bytes(data=m.data, mime_type=m.mime_type) for m in req.media)
        return await self._generate(
            contents=contents,
            system_instruction=prompts.analysis_system(self.categories.guide()),
            schema=self._schemas().analysis,
            temperature=0.2,
            parse=lambda text: parse_analysis(
                text, tz=self.tz, fallback_time=base_time, fallback_text=req.text, categories=self.categories
            ),
        )

    # ── ② 답장 수정 ─────────────────────────────

    async def edit(self, *, logs: Sequence[LifeLog], instruction: str, now: str) -> ParsedEdit:
        logs = list(logs)
        if not logs:
            raise AIError("수정할 기록을 찾지 못했어요.")
        prompt = prompts.build_edit_prompt(logs=logs, instruction=instruction, now=now, tz=self.tz)
        return await self._generate(
            contents=[prompt],
            system_instruction=prompts.edit_system(self.categories.guide()),
            schema=self._schemas().edit,
            temperature=0.1,
            parse=lambda text: parse_edit(text, current=logs, tz=self.tz, categories=self.categories),
        )

    # ── ③ 하루 3줄 회고 ─────────────────────────

    async def daily_summary(self, *, day: date, logs: Sequence[LifeLog]) -> list[str]:
        logs = list(logs)
        if not logs:
            return []
        prompt = prompts.build_daily_summary_prompt(day=day, logs=logs, tz=self.tz)
        return await self._generate(
            contents=[prompt],
            system_instruction=prompts.DAILY_SUMMARY_SYSTEM,
            schema=AIDailySummary,
            temperature=0.7,
            parse=parse_daily_summary,
        )

    # ── ④ 하루 일기 ─────────────────────────────

    async def diary(
        self, *, day: date, logs: Sequence[LifeLog], own_words: dict[int, str] | None = None
    ) -> ParsedDiary:
        logs = list(logs)
        if not logs:
            raise AIError("이 날은 기록이 없어요.")
        prompt = prompts.build_diary_prompt(day=day, logs=logs, tz=self.tz, own_words=own_words)
        return await self._generate(
            contents=[prompt],
            system_instruction=prompts.DIARY_SYSTEM,
            schema=AIDiary,
            temperature=0.9,
            parse=parse_diary,
        )

    # ── ⑤ 카테고리 제안 ─────────────────────────

    async def suggest_categories(self, *, prompt: str, min_count: int, max_suggestions: int) -> list[ParsedSuggestion]:
        return await self._generate(
            contents=[prompt],
            system_instruction=prompts.category_suggest_system(min_count=min_count, max_suggestions=max_suggestions),
            schema=AICategorySuggestions,
            temperature=0.2,
            parse=parse_category_suggestions,
        )
