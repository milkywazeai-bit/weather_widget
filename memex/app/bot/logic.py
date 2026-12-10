"""텔레그램 봇의 동작 (텔레그램 라이브러리와 분리해 테스트할 수 있게 함).

메시지를 보내고 고치는 일은 ``Messenger`` 를 통해서만 한다.
실제 실행 시에는 python-telegram-bot 구현(telegram_bot.PTBMessenger)이,
테스트에서는 가짜 구현이 들어간다.
"""

from __future__ import annotations

import logging
from typing import Any, Protocol

from app.bot.album_buffer import DEFAULT_DELAY, AlbumBuffer, AlbumState
from app.bot.keyboards import BTN_RECENT, BTN_TODAY, main_keyboard
from app.db.models import LifeLog
from app.formatting import CATEGORY_EMOJI, WEEKDAYS, format_list_line, format_saved_message, hhmm
from app.server import AppServices
from app.services.gemini_service import AIError
from app.services.ingestion_service import OnDone, ProcessResult
from app.timeutil import today

logger = logging.getLogger(__name__)

MAX_TEXT = 4000  # 텔레그램 메시지 최대 4096자
RECEIVED_TEXT = "📥 접수했어요. 분석 중…"
UNSUPPORTED_TEXT = "글·음성·사진(앨범, 파일로 보낸 이미지 포함)만 기록할 수 있어요."
WELCOME_TEXT = """\
📒 Memex 기록 비서예요.

아무 형식 없이 보내기만 하면 AI가 시각·카테고리·태그를 정리해 평생 연대기로 쌓아 둬요.
• 글: "칼국수 먹었다", "어제 점심에 동료랑 제육"
• 음성: 걸으면서 여러 이야기를 말해도 사건별로 나눠 저장
• 사진: 음식·영수증·장소 (여러 장도 한 번에)
  └ 촬영 시각까지 남기려면 📎 → 파일 로 보내세요
• 아래 버튼: 오늘 요약, 최근 기록, 원터치 루틴"""


def clip(text: str) -> str:
    return text if len(text) <= MAX_TEXT else text[: MAX_TEXT - 1] + "…"


class Messenger(Protocol):
    async def send(self, chat_id: int, text: str, *, reply_to: int | None = None, reply_markup: Any = None) -> int:
        """메시지를 보내고 message_id 를 돌려준다."""

    async def edit(self, chat_id: int, message_id: int, text: str, *, reply_markup: Any = None) -> None:
        """보낸 메시지를 고친다."""


class BotLogic:
    def __init__(self, services: AppServices, messenger: Messenger, *, album_delay: float = DEFAULT_DELAY):
        self.svc = services
        self.messenger = messenger
        self.tz = services.settings.tz
        self.albums = AlbumBuffer(services.ingestion, self._on_album_flush, delay=album_delay)
        self.routines = {r.label: r for r in services.settings.routine_list}

    @property
    def keyboard(self):
        return main_keyboard(list(self.routines.values()))

    # ── 결과 알림 ───────────────────────────────

    def result_markup(self, logs: list[LifeLog]) -> Any:
        """확인 메시지 아래 붙일 버튼 (7단계: 카테고리 변경·삭제)."""
        return None

    def result_text(self, result: ProcessResult) -> str:
        if result.ok:
            return clip(format_saved_message(result.logs, self.tz))
        return clip(
            f"⚠️ 원본은 안전하게 저장했어요.\n분류는 실패했어요: {result.error}\n/retry 로 다시 분류할 수 있어요."
        )

    async def show_result(
        self, chat_id: int, result: ProcessResult, *, edit_message_id: int | None = None, reply_to: int | None = None
    ) -> int | None:
        """처리 결과를 보여준다: '접수' 메시지를 결과로 고치거나, 실패하면 새로 보낸다."""
        text = self.result_text(result)
        markup = self.result_markup(result.logs) if result.ok else None
        message_id = None
        if edit_message_id is not None:
            try:
                await self.messenger.edit(chat_id, edit_message_id, text, reply_markup=markup)
                message_id = edit_message_id
            except Exception:
                logger.warning("결과 메시지 수정 실패 → 새로 보냄", exc_info=True)
        if message_id is None:
            message_id = await self.messenger.send(chat_id, text, reply_to=reply_to, reply_markup=markup)
        if result.ok and result.logs:
            # 답장 수정·버튼이 어떤 기록을 가리키는지 알 수 있도록 연결
            await self.svc.repo.set_bot_message_id([log.id for log in result.logs], message_id)
        return message_id

    def _on_done(self, chat_id: int, status_message_id: int | None, reply_to: int | None) -> OnDone:
        async def on_done(result: ProcessResult) -> None:
            await self.show_result(chat_id, result, edit_message_id=status_message_id, reply_to=reply_to)

        return on_done

    async def _acknowledge_and_submit(self, chat_id: int, reply_to: int, raw_id: int) -> None:
        """'접수' 답장을 먼저 보내고(1초 안), AI 분류는 백그라운드로."""
        status_id: int | None = None
        try:
            status_id = await self.messenger.send(chat_id, RECEIVED_TEXT, reply_to=reply_to)
        except Exception:
            logger.warning("접수 메시지 전송 실패 (기록은 저장됨)", exc_info=True)
        self.svc.ingestion.submit(raw_id, on_done=self._on_done(chat_id, status_id, reply_to))

    async def notify_recovered(self, result: ProcessResult) -> None:
        """서버 재시작 후 복구 처리된 텔레그램 기록의 결과를 새 메시지로 알린다."""
        raw = await self.svc.repo.get_raw_input(result.raw_input_id)
        if raw is None or raw.telegram_chat_id is None:
            return
        await self.show_result(raw.telegram_chat_id, result, reply_to=raw.telegram_message_id)

    # ── 입력 ────────────────────────────────────

    async def on_start(self, chat_id: int) -> None:
        await self.messenger.send(chat_id, WELCOME_TEXT, reply_markup=self.keyboard)

    async def on_text(self, chat_id: int, message_id: int, text: str) -> None:
        stripped = text.strip()
        if not stripped:
            return
        if stripped == BTN_TODAY:
            await self.today(chat_id)
            return
        if stripped == BTN_RECENT:
            await self.recent(chat_id)
            return
        if stripped in self.routines:
            await self.on_routine(chat_id, message_id, stripped)
            return
        raw = await self.svc.ingestion.create_input(
            source="telegram", input_type="text", text=stripped,
            telegram_chat_id=chat_id, telegram_message_id=message_id,
        )
        await self._acknowledge_and_submit(chat_id, message_id, raw.id)

    async def on_routine(self, chat_id: int, message_id: int, label: str) -> None:
        outcome = await self.svc.ingestion.record_routine(
            self.routines[label], source="telegram", telegram_chat_id=chat_id, telegram_message_id=message_id,
            on_done=self._on_done(chat_id, None, message_id),
        )
        if isinstance(outcome, ProcessResult):  # 카테고리 지정 루틴: 즉시 기록 완료
            await self.show_result(chat_id, outcome, reply_to=message_id)
        # 카테고리 없는 루틴은 AI 분류가 끝나면 on_done 이 결과를 보낸다

    def media_begin(self, *, chat_id: int, message_id: int, media_group_id: str | None) -> None:
        """파일 다운로드 시작 전에 호출 (앨범이면 묶음이 먼저 닫히지 않도록)."""
        if media_group_id:
            self.albums.begin(group_id=media_group_id, chat_id=chat_id, message_id=message_id)

    def media_failed(self, media_group_id: str | None) -> None:
        if media_group_id:
            self.albums.abort(media_group_id)

    async def on_media(
        self,
        chat_id: int,
        message_id: int,
        data: bytes,
        *,
        kind: str,  # "photo" | "voice"
        mime_type: str | None,
        filename: str | None = None,
        caption: str | None = None,
        media_group_id: str | None = None,
    ) -> None:
        # Save-First ①: 파일부터 디스크에 저장
        path = self.svc.ingestion.save_media(data, mime_type=mime_type, filename=filename)
        if media_group_id:
            await self.albums.add(
                group_id=media_group_id, chat_id=chat_id, message_id=message_id,
                media_path=path, kind=kind, caption=caption,
            )
            return
        # ②: 원본 저장 → 접수 답장 → ③ 백그라운드 분류
        raw = await self.svc.ingestion.create_input(
            source="telegram",
            input_type="voice" if kind == "voice" else "photo",
            text=caption,
            media_paths=[path],
            telegram_chat_id=chat_id,
            telegram_message_id=message_id,
        )
        await self._acknowledge_and_submit(chat_id, message_id, raw.id)

    async def _on_album_flush(self, state: AlbumState) -> None:
        await self._acknowledge_and_submit(state.chat_id, state.first_message_id, state.raw_id)

    async def on_unsupported(self, chat_id: int, message_id: int) -> None:
        await self.messenger.send(chat_id, UNSUPPORTED_TEXT, reply_to=message_id)

    # ── 조회 ────────────────────────────────────

    async def today(self, chat_id: int) -> None:
        day = today(self.tz)
        title = f"📊 {day.month}월 {day.day}일 ({WEEKDAYS[day.weekday()]})"
        try:
            logs, lines = await self.svc.ingestion.daily_summary(day)
            summary_error = None
        except AIError as exc:
            logs, lines, summary_error = await self.svc.ingestion.logs_for_day(day), [], str(exc)
        if not logs:
            await self.messenger.send(chat_id, f"{title}\n\n오늘은 아직 기록이 없어요.", reply_markup=self.keyboard)
            return
        out = [f"{title} 기록 {len(logs)}건", ""]
        for log in logs:
            out.append(f"{CATEGORY_EMOJI.get(log.category, '•')} {hhmm(log.event_time, self.tz)} {log.ai_summary}")
        out.append("")
        if lines:
            out.append("📝 하루 회고")
            out += [f"• {line}" for line in lines]
        elif summary_error:
            out.append(f"📝 회고를 만들지 못했어요: {summary_error}")
        elif self.svc.gemini is None:
            out.append("📝 AI 키가 없어 회고는 생략했어요.")
        await self.messenger.send(chat_id, clip("\n".join(out).rstrip()), reply_markup=self.keyboard)

    async def recent(self, chat_id: int, limit: int = 5) -> None:
        logs = await self.svc.repo.recent_life_logs(limit=limit)
        if not logs:
            await self.messenger.send(chat_id, "아직 저장된 기록이 없어요.", reply_markup=self.keyboard)
            return
        out = [f"🔎 최근 기록 {len(logs)}개", ""]
        out += [f"{i}. {format_list_line(log, self.tz)}" for i, log in enumerate(logs, start=1)]
        await self.messenger.send(chat_id, clip("\n".join(out)), reply_markup=self.keyboard)

    # ── 종료 ────────────────────────────────────

    def shutdown(self) -> None:
        self.albums.cancel_all()
