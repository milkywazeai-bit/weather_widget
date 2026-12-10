"""텔레그램 봇의 동작 (텔레그램 라이브러리와 분리해 테스트할 수 있게 함).

메시지를 보내고 고치는 일은 ``Messenger`` 를 통해서만 한다.
실제 실행 시에는 python-telegram-bot 구현(telegram_bot.PTBMessenger)이,
테스트에서는 가짜 구현이 들어간다.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import date, timedelta
from typing import Any, Protocol

from app.bot.album_buffer import DEFAULT_DELAY, AlbumBuffer, AlbumState
from app.bot.keyboards import (
    BTN_RECENT,
    BTN_TODAY,
    category_keyboard,
    diary_keyboard,
    main_keyboard,
    move_past_keyboard,
    parse_callback,
    parse_diary_callback,
    parse_suggestion_callback,
    result_keyboard,
    suggestion_keyboard,
)
from app.db.models import CategorySuggestion, LifeLog
from app.formatting import WEEKDAYS, format_list_line, format_log_line, format_saved_message, hhmm
from app.server import AppServices
from app.services.backup_service import BackupError, format_report
from app.services.category_advisor import AdvisorError
from app.services.diary_service import format_diary, parse_diary_arg
from app.services.google_auth import AuthError, NeedLogin
from app.services.gemini_service import AIError
from app.services.ingestion_service import OnDone, ProcessResult
from app.services.export_service import export_json, export_markdown
from app.timeutil import now_iso, today

logger = logging.getLogger(__name__)

MAX_TEXT = 4000  # 텔레그램 메시지 최대 4096자
RECEIVED_TEXT = "📥 접수했어요. 분석 중…"
UNSUPPORTED_TEXT = "글·음성·사진(앨범, 파일로 보낸 이미지 포함)만 기록할 수 있어요."
WELCOME_TEXT = """\
📒 나날 기록 비서예요.

아무 형식 없이 보내기만 하면 AI가 시각·카테고리·태그를 정리해 평생 연대기로 쌓아 둬요.
• 글: "칼국수 먹었다", "어제 점심에 동료랑 제육"
• 음성: 걸으면서 여러 이야기를 말해도 사건별로 나눠 저장
• 사진: 음식·영수증·장소 (여러 장도 한 번에)
  └ 촬영 시각까지 남기려면 📎 → 파일 로 보내세요
• 아래 버튼: 오늘 요약, 최근 기록, 원터치 루틴

✏️ 고치기: 봇의 ✅ 메시지에 '답장'으로 "점심 아니고 아침이야"처럼 보내거나 아래 버튼 사용
🔍 /search 키워드 · 🔄 /retry 실패한 기록 다시 분류 · 💾 /export 전체 백업
🗂️ /categories 카테고리 현황 · 💡 /suggest AI 에게 카테고리 정리 제안 받기 (매월 1일 자동)
☁️ /backup 구글 드라이브에 지금 백업 (처음엔 연결 안내, 이후 매일 새벽 자동)
📖 /diary 하루 일기 쓰기 (매일 아침 8시에 어제 일기가 자동으로 와요 · /diary 어제 · /diary 다시)
🌐 /web 웹 화면 주소와 접속 키"""

DRIVE_NOT_SET = """☁️ 구글 드라이브 백업이 아직 설정되지 않았어요.
서버 .env 에 GOOGLE_CLIENT_ID 와 GOOGLE_CLIENT_SECRET 을 넣고 다시 켜 주세요.
(만드는 방법은 README 의 '구글 드라이브 백업' 부분에 있어요)"""


def clip(text: str) -> str:
    return text if len(text) <= MAX_TEXT else text[: MAX_TEXT - 1] + "…"


class Messenger(Protocol):
    async def send(self, chat_id: int, text: str, *, reply_to: int | None = None, reply_markup: Any = None) -> int:
        """메시지를 보내고 message_id 를 돌려준다."""

    async def edit(self, chat_id: int, message_id: int, text: str, *, reply_markup: Any = None) -> None:
        """보낸 메시지를 고친다."""

    async def send_document(self, chat_id: int, filename: str, data: bytes, *, caption: str | None = None) -> None:
        """파일을 보낸다."""


class BotLogic:
    def __init__(self, services: AppServices, messenger: Messenger, *, album_delay: float = DEFAULT_DELAY):
        self.svc = services
        self.messenger = messenger
        self.tz = services.settings.tz
        self.albums = AlbumBuffer(services.ingestion, self._on_album_flush, delay=album_delay)
        self.routines = {r.label: r for r in services.settings.routine_list}
        self._background: set[asyncio.Task] = set()

    @property
    def keyboard(self):
        return main_keyboard(list(self.routines.values()))

    # ── 결과 알림 ───────────────────────────────

    def result_markup(self, logs: list[LifeLog]) -> Any:
        """확인 메시지 아래 붙일 버튼: [📂 카테고리 변경] [🗑️ 삭제]."""
        return result_keyboard(logs)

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

    async def on_text(
        self, chat_id: int, message_id: int, text: str, *, reply_to_bot_message_id: int | None = None
    ) -> None:
        stripped = text.strip()
        if not stripped:
            return
        if reply_to_bot_message_id is not None and stripped not in (BTN_TODAY, BTN_RECENT, *self.routines):
            # 봇 메시지에 대한 답장은 항상 '수정 지시'로만 처리 (새 기록과 섞이지 않게)
            await self.on_reply_edit(chat_id, message_id, reply_to_bot_message_id, stripped)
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

    # ── 인라인 버튼 (카테고리 변경 · 삭제) ─────────

    async def render_bot_message(self, chat_id: int, message_id: int, *, reply_markup: Any = "default") -> None:
        """확인 메시지를 DB의 최신 상태로 다시 그린다 (삭제한 기록은 표시만 남김)."""
        logs = await self.svc.repo.get_life_logs_by_bot_message(message_id, include_deleted=True)
        if not logs:
            return
        markup = result_keyboard(logs) if reply_markup == "default" else reply_markup
        await self.messenger.edit(chat_id, message_id, clip(format_saved_message(logs, self.tz)), reply_markup=markup)

    async def on_callback(self, chat_id: int, message_id: int, data: str | None) -> str | None:
        """버튼을 눌렀을 때. 돌려준 문자열은 화면 위쪽에 잠깐 뜨는 알림."""
        if data and data.startswith("g:"):
            return await self.on_suggestion_callback(chat_id, message_id, data)
        if data and data.startswith("y:"):
            return await self.on_diary_callback(chat_id, message_id, data)
        parsed = parse_callback(data)
        if parsed is None:
            return "알 수 없는 버튼이에요."
        action, log_id, extra = parsed
        log = await self.svc.repo.get_life_log(log_id, include_deleted=True)
        # 다른 메시지의 기록을 가리키는 조작된 버튼 방지
        if log is None or log.bot_message_id != message_id:
            return "이 기록을 찾을 수 없어요."

        if action == "c":  # 카테고리 고르기 화면
            if log.is_deleted:
                return "삭제된 기록이에요."
            await self.render_bot_message(
                chat_id, message_id, reply_markup=category_keyboard(log, self.svc.categories.active)
            )
            return None
        if action == "b":  # 취소
            await self.render_bot_message(chat_id, message_id)
            return None
        if action == "s":  # 카테고리 설정
            target = self.svc.categories.by_id(extra)
            if target is None or not target.is_active:
                return "지금은 쓰지 않는 카테고리예요."
            category = target.name
            updated = await self.svc.repo.update_life_log(log_id, category=category)
            if updated is None:
                return "삭제된 기록은 바꿀 수 없어요."
            await self.render_bot_message(chat_id, message_id)
            return f"📂 '{category}'(으)로 바꿨어요"
        if action == "d":  # 삭제 (Soft Delete)
            await self.svc.repo.soft_delete_life_log(log_id)
            await self.render_bot_message(chat_id, message_id)
            return "🗑️ 삭제 완료"
        if action == "u":  # 삭제 되돌리기
            await self.svc.repo.restore_life_log(log_id)
            await self.render_bot_message(chat_id, message_id)
            return "↩️ 되돌렸어요"
        return None

    # ── 답장으로 자연어 수정 ────────────────────

    async def on_reply_edit(self, chat_id: int, message_id: int, replied_message_id: int, instruction: str) -> None:
        """봇의 확인 메시지에 '답장'으로 보낸 글 = 그 기록을 고치라는 지시 (새 기록을 만들지 않음)."""
        logs = await self.svc.repo.get_life_logs_by_bot_message(replied_message_id)
        if not logs:
            await self.messenger.send(
                chat_id,
                "이 메시지에는 고칠 기록이 없어요.\n새로 기록하려면 답장 없이 그냥 보내 주세요.",
                reply_to=message_id,
            )
            return
        status_id = await self.messenger.send(chat_id, "✏️ 고치는 중…", reply_to=message_id)
        try:
            updated, reply = await self.svc.ingestion.edit_by_instruction(logs, instruction)
        except AIError as exc:
            await self.messenger.edit(chat_id, status_id, f"⚠️ 고치지 못했어요: {exc}")
            return
        if not updated:
            await self.messenger.edit(chat_id, status_id, f"🤔 {reply}")
            return
        lines = [f"✏️ {reply}"] + [f"→ {format_log_line(log, self.tz)}" for log in updated]
        await self.messenger.edit(chat_id, status_id, clip("\n".join(lines)))
        try:
            await self.render_bot_message(chat_id, replied_message_id)  # 원래 확인 메시지도 최신 내용으로
        except Exception:
            logger.warning("원래 확인 메시지 갱신 실패", exc_info=True)

    # ── 검색 · 재시도 · 백업 ────────────────────

    async def search(self, chat_id: int, keyword: str, limit: int = 10) -> None:
        keyword = keyword.strip()
        if not keyword:
            await self.messenger.send(chat_id, "사용법: /search 칼국수\n요약·원문·태그·장소·인물에서 찾아요.")
            return
        logs = await self.svc.repo.search_life_logs(keyword, limit=limit)
        if not logs:
            await self.messenger.send(chat_id, f"🔍 '{keyword}' 기록이 없어요.")
            return
        out = [f"🔍 '{keyword}' 최근 {len(logs)}건", ""]
        out += [f"{i}. {format_list_line(log, self.tz)}" for i, log in enumerate(logs, start=1)]
        await self.messenger.send(chat_id, clip("\n".join(out)))

    async def retry(self, chat_id: int) -> None:
        async def on_done(result: ProcessResult) -> None:
            raw = await self.svc.repo.get_raw_input(result.raw_input_id)
            target = raw.telegram_chat_id if raw and raw.telegram_chat_id else chat_id
            reply_to = raw.telegram_message_id if raw and raw.telegram_chat_id else None
            await self.show_result(target, result, reply_to=reply_to)

        ids = await self.svc.ingestion.retry_failed(on_done=on_done)
        if not ids:
            await self.messenger.send(chat_id, "✨ 다시 분류할 실패 기록이 없어요.")
            return
        await self.messenger.send(chat_id, f"🔄 실패했던 기록 {len(ids)}건을 다시 분류할게요. 끝나는 대로 알려 드려요.")

    async def export(self, chat_id: int) -> None:
        logs = await self.svc.repo.all_life_logs()
        if not logs:
            await self.messenger.send(chat_id, "아직 내보낼 기록이 없어요.")
            return
        stamp = now_iso(self.tz)
        day = today(self.tz).strftime("%Y%m%d")
        markdown = export_markdown(logs, tz=self.tz, exported_at=stamp)
        full = export_json(logs, await self.svc.repo.all_raw_inputs(), exported_at=stamp)
        await self.messenger.send_document(
            chat_id, f"nanal_{day}.md", markdown, caption=f"📒 날짜별 기록 {len(logs)}건 (읽기용)"
        )
        await self.messenger.send_document(
            chat_id, f"nanal_{day}.json", full, caption="💾 전체 백업 (원본 입력 포함, 복원용)"
        )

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
            out.append(f"{self.svc.categories.emoji(log.category)} {hhmm(log.event_time, self.tz)} {log.ai_summary}")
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

    # ── 카테고리 현황 · AI 제안 ─────────────────

    def _cat(self, name: str | None) -> str:
        return f"{self.svc.categories.emoji(name or '')} '{name}'"

    def suggestion_text(self, s: CategorySuggestion) -> str:
        days = self.svc.advisor.window_days
        if s.kind == "add":
            lines = [
                "💡 카테고리 제안", "",
                f"{s.emoji or '🏷️'} '{s.name}' 카테고리를 새로 만들까요?",
                f"• 분류 기준: {s.description}",
                f"• 이유: {s.reason}",
                f"• 관련 태그: {', '.join(s.match_tags)} (최근 {days}일 {s.sample_count}건)",
            ]
        else:
            lines = [
                "💡 카테고리 정리 제안", "",
                f"{self._cat(s.name)} → {self._cat(s.target)} 로 합칠까요?",
                f"• 이유: {s.reason}",
                f"• 최근 {days}일 {s.sample_count}건",
                "합쳐도 기록은 지워지지 않고, 옮겨진 이력이 남아요.",
            ]
        return "\n".join(lines)

    async def send_suggestion(self, chat_id: int, s: CategorySuggestion) -> None:
        message_id = await self.messenger.send(chat_id, self.suggestion_text(s), reply_markup=suggestion_keyboard(s))
        await self.svc.repo.set_suggestion_message(s.id, message_id)

    async def suggest(self, chat_id: int, *, automatic: bool = False) -> None:
        """/suggest (또는 매월 자동). 자동일 때는 새 제안이 있을 때만 말을 건다."""
        advisor = self.svc.advisor
        status_id = None
        if not automatic:
            status_id = await self.messenger.send(chat_id, f"🔍 최근 {advisor.window_days}일 기록을 살펴보는 중…")
        try:
            run = await advisor.suggest()
        except AIError as exc:
            if automatic:
                raise
            await self.messenger.edit(chat_id, status_id, f"⚠️ 제안을 만들지 못했어요: {exc}")
            return
        if automatic:
            if run.new:
                await self.messenger.send(chat_id, f"📅 월간 카테고리 점검: 제안 {len(run.new)}개가 있어요.")
                for s in run.new:
                    await self.send_suggestion(chat_id, s)
            return
        pending = await self.svc.repo.list_suggestions("pending")
        if not pending:
            text = run.skipped_reason or (
                f"✨ 지금은 바꿀 게 없어요. 지금 카테고리로 잘 정리되고 있어요.\n(최근 {advisor.window_days}일 기록 {run.total_logs}건)"
            )
            await self.messenger.edit(chat_id, status_id, text)
            return
        older = len(pending) - len(run.new)
        head = f"💡 제안 {len(pending)}개예요. 아래에서 골라 주세요."
        if older > 0:
            head += f"\n(이전에 답하지 않은 제안 {older}개 포함)"
        await self.messenger.edit(chat_id, status_id, head)
        for s in pending:
            await self.send_suggestion(chat_id, s)

    async def on_suggestion_callback(self, chat_id: int, message_id: int, data: str) -> str | None:
        parsed = parse_suggestion_callback(data)
        if parsed is None:
            return "알 수 없는 버튼이에요."
        action, sid = parsed
        s = await self.svc.repo.get_suggestion(sid)
        if s is None or s.bot_message_id != message_id:  # 조작된 버튼 · 다시 보낸 옛 메시지
            return "이 제안을 찾을 수 없어요."
        advisor = self.svc.advisor
        try:
            if action == "a":
                result = await advisor.accept(sid)
                if s.kind == "add":
                    cat = result.category
                    text = (f"✅ {cat.emoji} '{cat.name}' 카테고리를 만들었어요.\n"
                            f"이제부터 AI 가 이런 기록을 '{cat.name}'(으)로 분류해요.")
                    if result.movable_count:
                        text += f"\n\n지난 기록 중 태그가 맞는 {result.movable_count}건도 '{cat.name}'(으)로 옮길까요?"
                        await self.messenger.edit(chat_id, message_id, text, reply_markup=move_past_keyboard(s))
                    else:
                        await self.messenger.edit(chat_id, message_id, text)
                    return f"✅ '{cat.name}' 추가"
                await self.messenger.edit(
                    chat_id, message_id,
                    f"✅ '{s.name}' 을(를) {self._cat(s.target)} 에 합쳤어요.\n기록 {result.moved_count}건을 옮겼어요. "
                    "(이력은 기록마다 남아 있어요)",
                )
                return "✅ 합쳤어요"
            if action == "r":
                await advisor.reject(sid)
                what = f"'{s.name}' 추가" if s.kind == "add" else f"'{s.name}' → '{s.target}' 합치기"
                await self.messenger.edit(
                    chat_id, message_id, f"❌ {what} 제안을 거절했어요. 같은 제안은 다시 하지 않을게요."
                )
                return "거절했어요"
            if action == "m":
                moved = await advisor.move_past(sid)
                await self.messenger.edit(
                    chat_id, message_id,
                    f"✅ {s.emoji} '{s.name}' 카테고리를 만들었어요.\n📦 지난 기록 {moved}건을 '{s.name}'(으)로 옮겼어요.",
                )
                return f"📦 {moved}건 옮김"
            if action == "f":
                await advisor.keep_future_only(sid)
                await self.messenger.edit(
                    chat_id, message_id,
                    f"✅ {s.emoji} '{s.name}' 카테고리를 만들었어요.\n🆕 지난 기록은 그대로 두고, 앞으로의 기록만 분류해요.",
                )
                return "앞으로만 적용"
        except AdvisorError as exc:
            return str(exc)
        return None

    async def categories(self, chat_id: int) -> None:
        advisor = self.svc.advisor
        active, merged = await advisor.overview()
        out = [f"🗂️ 카테고리 (사용 중 {len(active)}개 / 최대 {advisor.max_active}개)", ""]
        out += [
            f"{c.emoji} {c.name} — 전체 {total}건 · 최근 {advisor.window_days}일 {recent}건"
            for c, total, recent in active
        ]
        if merged:
            out += ["", "📦 합쳐진 카테고리"]
            out += [f"• {c.emoji} {c.name} → {self.svc.categories.resolve(c.name) or c.merged_into}" for c in merged]
        out += ["", "💡 /suggest 로 AI 에게 정리 제안을 받을 수 있어요. (매월 1일 자동 점검)"]
        await self.messenger.send(chat_id, clip("\n".join(out)))

    # ── 하루 일기 ───────────────────────────────

    async def diary(self, chat_id: int, arg: str = "") -> None:
        """/diary [오늘|어제|그제|12/3|2026-12-03] [다시] — 날짜가 없으면 오늘(기록이 없으면 어제)."""
        service = self.svc.diary
        now_day = service.today()
        try:
            day, force = parse_diary_arg(arg, now_day)
        except ValueError as exc:
            await self.messenger.send(chat_id, f"📖 {exc}\n예) /diary · /diary 어제 · /diary 12/3 · /diary 오늘 다시")
            return
        if day is None:
            day = now_day if await service.logs_for_day(now_day) else now_day - timedelta(days=1)
        if day > now_day:
            await self.messenger.send(chat_id, "📖 아직 오지 않은 날이에요.")
            return
        status_id = await self.messenger.send(chat_id, f"✍️ {day.month}월 {day.day}일 일기를 쓰는 중이에요…")
        self._spawn(self._write_diary(chat_id, status_id, day, force=force))

    async def _write_diary(self, chat_id: int, message_id: int, day: date, *, force: bool) -> None:
        try:
            diary, _ = await self.svc.diary.write(day, force=force)
        except AIError as exc:
            await self.messenger.edit(chat_id, message_id, f"📖 일기를 쓰지 못했어요: {exc}")
            return
        except Exception:
            logger.exception("일기 쓰기 실패")
            await self.messenger.edit(chat_id, message_id, "📖 일기를 쓰다가 문제가 생겼어요. 잠시 뒤 다시 해 주세요.")
            return
        if diary is None:
            await self.messenger.edit(chat_id, message_id, f"📖 {day.month}월 {day.day}일에는 기록이 없어 쓸 일기가 없어요.")
            return
        await self.messenger.edit(chat_id, message_id, clip(format_diary(diary)), reply_markup=diary_keyboard(diary.day))

    async def send_diary(self, chat_id: int, diary) -> None:
        await self.messenger.send(chat_id, clip(format_diary(diary)), reply_markup=diary_keyboard(diary.day))

    async def on_diary_callback(self, chat_id: int, message_id: int, data: str) -> str | None:
        day = parse_diary_callback(data)
        if day is None:
            return "알 수 없는 버튼이에요."
        await self.messenger.edit(chat_id, message_id, "✍️ 일기를 다시 쓰는 중이에요…")
        self._spawn(self._write_diary(chat_id, message_id, date.fromisoformat(day), force=True))
        return None

    # ── 웹 화면 안내 ────────────────────────────

    async def web(self, chat_id: int) -> None:
        settings = self.svc.settings
        url = settings.public_url.strip() or f"http://{settings.host}:{settings.port}"
        if not settings.api_enabled:
            await self.messenger.send(chat_id, f"🌐 웹 화면: {url}\n⚠️ 서버에 API_SECRET_KEY 가 없어 웹을 쓸 수 없어요.")
            return
        await self.messenger.send(chat_id, (
            f"🌐 웹 화면: {url}\n"
            f"🔑 API 키 (처음 한 번 입력):\n{settings.api_secret_key}\n\n"
            "키는 비밀번호예요. 웹에 입력한 뒤 이 메시지는 지워도 돼요 (/web 으로 언제든 다시 볼 수 있어요)."
        ))

    # ── 구글 드라이브 백업 ──────────────────────

    async def backup(self, chat_id: int, arg: str = "") -> None:
        service = self.svc.backup
        if service is None:
            await self.messenger.send(chat_id, DRIVE_NOT_SET)
            return
        arg = arg.strip()
        if arg in ("해제", "연결해제", "logout"):
            await service.disconnect()
            await self.messenger.send(chat_id, "🔌 구글 드라이브 연결을 해제했어요. 드라이브에 올린 파일은 그대로 있어요.\n다시 연결하려면 /backup")
            return
        if not service.connected:
            await self.connect_drive(chat_id)
            return
        if service.running:
            await self.messenger.send(chat_id, "☁️ 이미 백업 중이에요. 끝나면 알려 드릴게요.")
            return
        self._spawn(self._run_backup(chat_id))  # 오래 걸릴 수 있어 뒤에서 (그동안에도 기록은 계속 받음)

    def _spawn(self, coro) -> asyncio.Task:
        task = asyncio.create_task(coro)
        self._background.add(task)
        task.add_done_callback(self._background.discard)
        return task

    async def wait_background(self) -> None:
        """(테스트용) 뒤에서 돌고 있는 작업이 끝날 때까지."""
        while self._background:
            await asyncio.gather(*list(self._background), return_exceptions=True)

    async def connect_drive(self, chat_id: int) -> None:
        service = self.svc.backup

        async def on_done(account: str | None, error: Exception | None) -> None:
            if error is not None:
                await self.messenger.send(chat_id, f"⚠️ 구글 드라이브 연결 실패: {error}\n다시 하려면 /backup")
                return
            await self.messenger.send(
                chat_id, f"✅ 구글 드라이브 연결 완료{f' ({account})' if account else ''}\n첫 백업을 시작할게요. 사진이 많으면 조금 걸려요."
            )
            await self._run_backup(chat_id)

        try:
            login = await service.start_login(on_done)
        except AuthError as exc:
            await self.messenger.send(chat_id, f"⚠️ {exc}")
            return
        await self.messenger.send(chat_id, (
            "☁️ 구글 드라이브 연결하기 (처음 한 번만)\n\n"
            f"1. 이 주소를 여세요: {login.verification_url}\n"
            f"2. 코드 입력: {login.user_code}\n"
            "3. 백업할 구글 계정 선택 → [허용]\n\n"
            f"나날이 만든 파일만 접근할 수 있어요 (내 드라이브의 다른 파일은 못 봐요).\n"
            f"코드는 {login.expires_in_minutes}분 동안 유효해요. 연결되면 바로 알려 드릴게요."
        ))

    async def _run_backup(self, chat_id: int) -> None:
        service = self.svc.backup
        status_id = await self.messenger.send(chat_id, "☁️ 백업 중…")
        try:
            report = await service.run()
        except NeedLogin as exc:
            await self.messenger.edit(chat_id, status_id, f"⚠️ {exc}\n/backup 을 한 번 더 보내면 다시 연결할 수 있어요.")
            return
        except BackupError as exc:
            await self.messenger.edit(chat_id, status_id, f"⚠️ 백업 실패: {exc}")
            return
        await self.messenger.edit(chat_id, status_id, format_report(report, service.folder_name))

    # ── 종료 ────────────────────────────────────

    def shutdown(self) -> None:
        self.albums.cancel_all()
        for task in list(self._background):
            task.cancel()
