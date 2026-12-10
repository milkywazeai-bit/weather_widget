"""텔레그램 앨범(media_group_id) 묶음 처리.

텔레그램은 사진 여러 장을 메시지 여러 개로 따로 보낸다 (같은 media_group_id).
이를 **원본 입력 1건**으로 합쳐 AI 에게 한 번에 분석시킨다.

    사진1 도착 → (다운로드·저장) → 원본 새로 생성(pending), 1.5초 타이머 시작
    사진2 도착 → (다운로드·저장) → 같은 원본에 추가, 타이머 다시 1.5초
    …마지막 사진 후 1.5초 조용 → on_flush (접수 메시지 + AI 분류 예약)

- 사진 1장이 도착하는 즉시 DB에 기록하므로(Save-First), 대기 중 서버가 꺼져도
  원본은 pending 으로 남아 다음 실행 때 복구된다.
- 다운로드 중인 사진이 있으면(begin~add 사이) 묶음을 닫지 않는다.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field

from app.services.ingestion_service import IngestionService

logger = logging.getLogger(__name__)

DEFAULT_DELAY = 1.5


@dataclass
class AlbumState:
    group_id: str
    chat_id: int
    first_message_id: int
    raw_id: int | None = None
    count: int = 0
    downloading: int = 0
    kinds: set[str] = field(default_factory=set)
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    timer: asyncio.Task | None = None


OnFlush = Callable[[AlbumState], Awaitable[None]]


class AlbumBuffer:
    def __init__(self, ingestion: IngestionService, on_flush: OnFlush, *, delay: float = DEFAULT_DELAY):
        self.ingestion = ingestion
        self.on_flush = on_flush
        self.delay = delay
        self._groups: dict[str, AlbumState] = {}

    def __contains__(self, group_id: str) -> bool:
        return group_id in self._groups

    def _state(self, group_id: str, chat_id: int, message_id: int) -> AlbumState:
        state = self._groups.get(group_id)
        if state is None:
            state = AlbumState(group_id=group_id, chat_id=chat_id, first_message_id=message_id)
            self._groups[group_id] = state
        return state

    def begin(self, *, group_id: str, chat_id: int, message_id: int) -> None:
        """사진 다운로드를 시작할 때 호출: 다운로드가 끝날 때까지 묶음을 닫지 않는다."""
        state = self._state(group_id, chat_id, message_id)
        state.downloading += 1
        self._cancel_timer(state)

    def abort(self, group_id: str) -> None:
        """다운로드 실패 시: begin 을 취소한다."""
        state = self._groups.get(group_id)
        if state is None:
            return
        state.downloading = max(0, state.downloading - 1)
        if state.downloading == 0:
            if state.raw_id is None:
                self._groups.pop(group_id, None)  # 저장된 사진이 하나도 없음
            else:
                self._restart_timer(state)

    async def add(
        self,
        *,
        group_id: str,
        chat_id: int,
        message_id: int,
        media_path: str,
        kind: str,  # "photo" | "voice"
        caption: str | None = None,
    ) -> AlbumState:
        """다운로드·저장이 끝난 사진 1장을 묶음에 넣는다."""
        state = self._state(group_id, chat_id, message_id)
        async with state.lock:
            state.kinds.add(kind)
            input_type = "photo" if state.kinds == {"photo"} else "mixed"
            if state.raw_id is None:
                raw = await self.ingestion.create_input(
                    source="telegram",
                    input_type=input_type,
                    text=caption,
                    media_paths=[media_path],
                    telegram_chat_id=chat_id,
                    telegram_message_id=state.first_message_id,
                    media_group_id=group_id,
                )
                state.raw_id = raw.id
            else:
                await self.ingestion.repo.append_raw_media(
                    state.raw_id, [media_path], text=caption, input_type=input_type
                )
            state.count += 1
            state.downloading = max(0, state.downloading - 1)
            if state.downloading == 0:
                self._restart_timer(state)
        return state

    def _cancel_timer(self, state: AlbumState) -> None:
        if state.timer is not None and not state.timer.done():
            state.timer.cancel()
        state.timer = None

    def _restart_timer(self, state: AlbumState) -> None:
        self._cancel_timer(state)
        state.timer = asyncio.create_task(self._fire(state.group_id), name=f"album-{state.group_id}")

    async def _fire(self, group_id: str) -> None:
        await asyncio.sleep(self.delay)
        state = self._groups.get(group_id)
        if state is None or state.downloading:
            return
        self._groups.pop(group_id, None)
        if state.raw_id is None:
            return
        try:
            await self.on_flush(state)
        except Exception:
            logger.exception("앨범 %s 처리 예약 실패 (원본 %s 은 pending 으로 남음)", group_id, state.raw_id)

    async def flush_all(self) -> None:
        """기다리지 않고 남은 묶음을 모두 닫는다 (테스트·종료용)."""
        for group_id in list(self._groups):
            state = self._groups.pop(group_id)
            self._cancel_timer(state)
            if state.raw_id is not None:
                await self.on_flush(state)

    def cancel_all(self) -> None:
        """종료 시: 타이머만 멈춘다. 저장된 원본은 pending 으로 남아 다음 실행 때 복구된다."""
        for state in self._groups.values():
            self._cancel_timer(state)
        self._groups.clear()
