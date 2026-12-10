"""공통 수집 파이프라인 (텔레그램 봇·REST API·웹이 모두 이곳을 통과한다).

Save-First 흐름::

    ① 파일 저장 (save_media)           ─┐ 여기까지 끝나면 "접수 완료".
    ② 원본 저장 (create_input, pending) ─┘ 이후 무슨 일이 생겨도 기록은 남는다.
    ③ 백그라운드 AI 분류 (submit → process)
         성공 → life_logs N건 + processed
         실패 → failed + 오류 메시지   (→ /retry 로 재처리, 서버 재시작 시 pending 자동 복구)
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from datetime import date
from typing import Any
from zoneinfo import ZoneInfo

from app.config import Routine
from app.constants import STATUS_FAILED, STATUS_PENDING, STATUS_PROCESSED
from app.db.models import LifeLog, LifeLogQuery, NewLifeLog, RawInput
from app.db.repository import Repository
from app.services.categories import CategoryRegistry
from app.services.gemini_service import AIError, AnalysisRequest, GeminiService, MediaPart
from app.services.media_storage import MediaStorage, ext_for, mime_for
from app.services.photo_metadata import extract_metadata, prepare_for_ai
from app.timeutil import day_range, now, now_iso

logger = logging.getLogger(__name__)

NO_AI_MESSAGE = "GEMINI_API_KEY 가 설정되지 않아 AI 분류를 하지 못했어요. 키를 넣은 뒤 /retry 로 다시 분류할 수 있어요."


@dataclass
class ProcessResult:
    raw_input_id: int
    logs: list[LifeLog] = field(default_factory=list)
    error: str | None = None

    @property
    def ok(self) -> bool:
        return self.error is None


OnDone = Callable[[ProcessResult], Awaitable[None]]


class IngestionService:
    def __init__(
        self,
        repo: Repository,
        media: MediaStorage,
        gemini: GeminiService | None,
        tz: ZoneInfo,
        *,
        max_concurrency: int = 2,
        categories: CategoryRegistry | None = None,
    ):
        self.repo = repo
        self.media = media
        self.gemini = gemini
        self.tz = tz
        self.categories = categories or (gemini.categories if gemini else CategoryRegistry.static_base())
        self._ai_slots = asyncio.Semaphore(max_concurrency)  # Gemini 동시 호출 제한
        self._tasks: set[asyncio.Task] = set()
        self._in_flight: set[int] = set()

    # ── ① 파일 저장 ─────────────────────────────

    def save_media(
        self, data: bytes, *, mime_type: str | None = None, filename: str | None = None
    ) -> str:
        """사진·음성 파일을 디스크에 저장하고 DB용 경로를 돌려준다."""
        return self.media.save_bytes(data, when=now(self.tz), ext=ext_for(mime_type, filename))

    # ── ② 원본 저장 ─────────────────────────────

    async def create_input(
        self,
        *,
        source: str,
        input_type: str,
        text: str | None = None,
        media_paths: Sequence[str] = (),
        recorded_at: str | None = None,
        telegram_chat_id: int | None = None,
        telegram_message_id: int | None = None,
        media_group_id: str | None = None,
        extra_metadata: dict[str, Any] | None = None,
    ) -> RawInput:
        text = text.strip() if text and text.strip() else None
        return await self.repo.create_raw_input(
            source=source,
            input_type=input_type,
            raw_text=text,
            media_paths=media_paths,
            recorded_at=recorded_at or now_iso(self.tz),
            telegram_chat_id=telegram_chat_id,
            telegram_message_id=telegram_message_id,
            media_group_id=media_group_id,
            extra_metadata=extra_metadata,
        )

    async def ingest(self, *, on_done: OnDone | None = None, **kwargs: Any) -> RawInput:
        """원본 저장 + 백그라운드 분류 예약. 저장이 끝나는 즉시 돌아온다."""
        raw = await self.create_input(**kwargs)
        self.submit(raw.id, on_done=on_done)
        return raw

    # ── ③ AI 분류 ───────────────────────────────

    def submit(self, raw_id: int, *, on_done: OnDone | None = None) -> asyncio.Task | None:
        """백그라운드 분류 예약. 이미 처리 중인 원본이면 None."""
        if raw_id in self._in_flight:
            return None
        self._in_flight.add(raw_id)
        task = asyncio.create_task(self._run(raw_id, on_done), name=f"ingest-{raw_id}")
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    async def _run(self, raw_id: int, on_done: OnDone | None) -> ProcessResult:
        try:
            result = await self._process(raw_id)
        finally:
            self._in_flight.discard(raw_id)
        if on_done is not None:
            try:
                await on_done(result)
            except Exception:  # 알림 실패가 기록 처리를 망치지 않도록
                logger.exception("처리 완료 알림 실패 (raw_input=%s)", raw_id)
        return result

    async def process(self, raw_id: int) -> ProcessResult:
        """즉시(기다려서) 분류. 이미 처리 중이면 그 작업이 끝나길 기다리지 않고 오류로 알린다."""
        if raw_id in self._in_flight:
            return ProcessResult(raw_id, error="이미 처리 중인 기록이에요.")
        self._in_flight.add(raw_id)
        try:
            return await self._process(raw_id)
        finally:
            self._in_flight.discard(raw_id)

    async def _process(self, raw_id: int) -> ProcessResult:
        raw = await self.repo.get_raw_input(raw_id)
        if raw is None:
            return ProcessResult(raw_id, error="원본 기록을 찾을 수 없어요.")
        if raw.status == STATUS_PROCESSED:
            return ProcessResult(raw_id, logs=await self.repo.get_life_logs_by_raw_input(raw_id))
        try:
            return await self._classify(raw)
        except Exception as exc:
            message = str(exc) if isinstance(exc, AIError) else f"처리 중 오류: {exc!r}"
            if not isinstance(exc, AIError):
                logger.exception("원본 %s 처리 실패", raw_id)
            await self.repo.mark_raw_failed(raw_id, message)
            return ProcessResult(raw_id, error=message)

    async def _classify(self, raw: RawInput) -> ProcessResult:
        media_parts, photos = self._load_media(raw)
        if photos:
            # AI 결과와 무관하게 사진 정보는 원본에 먼저 남긴다
            await self.repo.update_raw_metadata(raw.id, {"photos": photos})
        if self.gemini is None:
            raise AIError(NO_AI_MESSAGE)

        taken = sorted(p["taken_at"] for p in photos if p.get("taken_at"))
        request = AnalysisRequest(
            recorded_at=raw.recorded_at,
            input_type=raw.input_type,
            text=raw.raw_text,
            media=media_parts,
            photo_taken_at=taken[0] if taken else None,  # 앨범이면 가장 이른 촬영 시각
        )
        async with self._ai_slots:
            parsed = await self.gemini.analyze(request)

        log_meta = {"photos": photos} if photos else {}
        for entry in parsed.entries:
            entry.media_paths = list(raw.media_paths)
            entry.extra_metadata = {**log_meta, **entry.extra_metadata}
        logs = await self.repo.save_life_logs(raw.id, parsed.entries, raw_text=parsed.raw_transcript)
        return ProcessResult(raw.id, logs=logs)

    def _load_media(self, raw: RawInput) -> tuple[list[MediaPart], list[dict[str, Any]]]:
        """디스크의 원본 파일 → AI 전송용 조각 + 사진 정보 목록."""
        parts: list[MediaPart] = []
        photos: list[dict[str, Any]] = []
        for path in raw.media_paths:
            mime = mime_for(path)
            try:
                data = self.media.read_bytes(path)
            except (OSError, ValueError) as exc:
                logger.warning("미디어 파일을 읽을 수 없음 %s: %r", path, exc)
                continue
            if mime.startswith("image/"):
                meta = extract_metadata(data, self.tz).to_dict()
                if meta:
                    photos.append({"path": path, **meta})
                safe = prepare_for_ai(data)  # GPS 등 메타데이터 제거 + 축소
                if safe is not None:
                    parts.append(MediaPart(safe, "image/jpeg"))
            elif mime.startswith("audio/"):
                parts.append(MediaPart(data, mime))  # .ogg 그대로
        return parts, photos

    # ── 루틴 버튼 ───────────────────────────────

    async def record_routine(
        self,
        routine: Routine,
        *,
        source: str = "telegram",
        telegram_chat_id: int | None = None,
        telegram_message_id: int | None = None,
        on_done: OnDone | None = None,
        wait: bool = False,
    ) -> ProcessResult | RawInput:
        """카테고리가 지정된 루틴은 AI 없이 즉시 기록(ProcessResult).

        카테고리가 없으면 일반 입력처럼 AI 분류: ``wait`` 이면 끝날 때까지 기다려 ProcessResult,
        아니면 백그라운드로 예약하고 RawInput 을 바로 돌려준다.
        """
        raw = await self.create_input(
            source=source,
            input_type="routine",
            text=routine.text,
            telegram_chat_id=telegram_chat_id,
            telegram_message_id=telegram_message_id,
            extra_metadata={"routine": routine.label},
        )
        # 루틴에 적힌 카테고리가 병합됐으면 합쳐진 곳으로, 아예 없으면 AI 가 분류
        category = self.categories.resolve(routine.category) if routine.category else None
        if routine.category and category is None:
            logger.warning("루틴 '%s' 의 카테고리 '%s' 가 없어 AI 로 분류합니다", routine.label, routine.category)
        if category is None:
            if wait:
                return await self.process(raw.id)
            self.submit(raw.id, on_done=on_done)
            return raw
        entry = NewLifeLog(
            event_time=raw.recorded_at,
            category=category,
            ai_summary=routine.text,
            sub_tags=routine.tags,
            extra_metadata={"routine": routine.label},
        )
        logs = await self.repo.save_life_logs(raw.id, [entry])
        return ProcessResult(raw.id, logs=logs)

    # ── 재시도 / 복구 ───────────────────────────

    async def retry_failed(self, *, on_done: OnDone | None = None, limit: int = 100) -> list[int]:
        """failed 원본을 다시 pending 으로 돌리고 재분류 예약. 예약한 원본 id 목록을 돌려준다."""
        ids: list[int] = []
        for raw in await self.repo.list_raw_inputs(STATUS_FAILED, limit=limit):
            await self.repo.mark_raw_pending(raw.id)
            if self.submit(raw.id, on_done=on_done) is not None:
                ids.append(raw.id)
        return ids

    async def recover_pending(self, *, on_done: OnDone | None = None, limit: int = 100) -> list[int]:
        """서버 시작 시: 이전 실행에서 처리하지 못한 pending 원본을 다시 예약."""
        ids: list[int] = []
        for raw in await self.repo.list_raw_inputs(STATUS_PENDING, limit=limit):
            if self.submit(raw.id, on_done=on_done) is not None:
                ids.append(raw.id)
        if ids:
            logger.info("미처리 원본 %d건 재처리 예약", len(ids))
        return ids

    # ── 수정 / 요약 ─────────────────────────────

    async def edit_by_instruction(self, logs: Sequence[LifeLog], instruction: str) -> tuple[list[LifeLog], str]:
        """답장 수정: AI 가 판단한 변경만 반영하고 (바뀐 기록들, 확인 문장)을 돌려준다."""
        if self.gemini is None:
            raise AIError(NO_AI_MESSAGE)
        async with self._ai_slots:
            result = await self.gemini.edit(logs=logs, instruction=instruction, now=now_iso(self.tz))
        updated: list[LifeLog] = []
        for log_id, changes in result.changes.items():
            log = await self.repo.update_life_log(log_id, **changes)
            if log is not None:
                updated.append(log)
        return updated, result.reply

    async def logs_for_day(self, day: date) -> list[LifeLog]:
        start, end = day_range(day, self.tz)
        return await self.repo.list_life_logs(LifeLogQuery(start=start, end=end, order="asc", limit=1000))

    async def daily_summary(self, day: date) -> tuple[list[LifeLog], list[str]]:
        """(그날 기록 시간순, AI 3줄 회고). 기록이 없으면 회고도 빈 목록."""
        logs = await self.logs_for_day(day)
        if not logs or self.gemini is None:
            return logs, []
        async with self._ai_slots:
            lines = await self.gemini.daily_summary(day=day, logs=logs)
        return logs, lines

    # ── 종료 ────────────────────────────────────

    async def wait_idle(self) -> None:
        """예약된 백그라운드 작업이 모두 끝날 때까지 대기 (테스트·종료용)."""
        while self._tasks:
            await asyncio.gather(*list(self._tasks), return_exceptions=True)

    async def shutdown(self, timeout: float = 10.0) -> None:
        """종료 시: 잠시 기다렸다가 남은 작업은 취소. 취소된 원본은 pending 으로 남아 다음 실행 때 복구된다."""
        if not self._tasks:
            return
        _, pending = await asyncio.wait(list(self._tasks), timeout=timeout)
        for task in pending:
            task.cancel()
        await asyncio.gather(*pending, return_exceptions=True)
