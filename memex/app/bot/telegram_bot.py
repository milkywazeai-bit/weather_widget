"""python-telegram-bot 연결부: 텔레그램 메시지 → BotLogic.

- 허용된 사용자(ALLOWED_TELEGRAM_USER_ID)의 1:1 대화만 처리하고, 그 외는 **아무 응답 없이** 무시한다.
- FastAPI 와 같은 이벤트 루프에서 polling 으로 동작 (공인 주소·HTTPS 불필요).
"""

from __future__ import annotations

import io
import logging
from typing import Any

from telegram import BotCommand, InputFile, Message, ReplyParameters, Update
from telegram.constants import ChatType
from telegram.error import BadRequest
from telegram.ext import (
    Application,
    ApplicationHandlerStop,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    TypeHandler,
    filters,
)

from app.bot.logic import BotLogic
from app.server import AppServices
from app.services.ingestion_service import ProcessResult
from app.services.scheduler import MonthlyTask

logger = logging.getLogger(__name__)

MAX_DOWNLOAD_BYTES = 20 * 1024 * 1024  # 텔레그램 봇이 받을 수 있는 파일 최대 크기
NEW_MESSAGES = filters.UpdateType.MESSAGE  # 수정된 메시지(edited_message)로 중복 기록되지 않도록

BOT_COMMANDS = [
    BotCommand("today", "오늘 기록과 3줄 회고"),
    BotCommand("recent", "최근 기록 5개"),
    BotCommand("search", "키워드로 기록 찾기 (예: /search 칼국수)"),
    BotCommand("retry", "AI 분류에 실패한 기록 다시 분류"),
    BotCommand("export", "전체 기록 백업 파일 받기"),
    BotCommand("categories", "카테고리 현황"),
    BotCommand("suggest", "AI 에게 카테고리 정리 제안 받기"),
    BotCommand("backup", "구글 드라이브에 지금 백업"),
    BotCommand("diary", "하루 일기 쓰기 (예: /diary 어제)"),
    BotCommand("web", "웹 화면 주소와 접속 키"),
    BotCommand("start", "사용법과 버튼 다시 보기"),
]


class PTBMessenger:
    def __init__(self, bot: Any):
        self.bot = bot

    async def send(self, chat_id: int, text: str, *, reply_to: int | None = None, reply_markup: Any = None) -> int:
        params = ReplyParameters(message_id=reply_to, allow_sending_without_reply=True) if reply_to else None
        message = await self.bot.send_message(chat_id, text, reply_parameters=params, reply_markup=reply_markup)
        return message.message_id

    async def edit(self, chat_id: int, message_id: int, text: str, *, reply_markup: Any = None) -> None:
        try:
            await self.bot.edit_message_text(text, chat_id=chat_id, message_id=message_id, reply_markup=reply_markup)
        except BadRequest as exc:
            if "not modified" not in str(exc).lower():  # 내용이 같아서 못 고친 건 문제 아님
                raise

    async def send_document(self, chat_id: int, filename: str, data: bytes, *, caption: str | None = None) -> None:
        await self.bot.send_document(chat_id, InputFile(io.BytesIO(data), filename=filename), caption=caption)


def is_allowed(update: Update, allowed_user_id: int) -> bool:
    """허용된 사용자의 1:1 대화인지. (그룹·채널, 다른 사람은 전부 차단)"""
    user = update.effective_user
    chat = update.effective_chat
    return (
        user is not None
        and user.id == allowed_user_id
        and (chat is None or chat.type == ChatType.PRIVATE)
    )


class TelegramBot:
    def __init__(self, services: AppServices):
        settings = services.settings
        self.allowed_user_id = settings.allowed_telegram_user_id
        self.app: Application = Application.builder().token(settings.telegram_bot_token).build()
        self.logic = BotLogic(services, PTBMessenger(self.app.bot))
        # 매월 1일 오전 9시 카테고리 점검 (1:1 대화의 chat id = 사용자 id)
        self.monthly = MonthlyTask(
            services.repo, settings.tz, key="category_suggest_month",
            job=lambda: self.logic.suggest(self.allowed_user_id, automatic=True),
        )
        self._register()

    # ── 핸들러 등록 ─────────────────────────────

    def _register(self) -> None:
        app = self.app
        app.add_handler(TypeHandler(Update, self._guard), group=-1)
        app.add_handler(CommandHandler(["start", "help"], self._cmd_start, filters=NEW_MESSAGES))
        app.add_handler(CommandHandler("today", self._cmd_today, filters=NEW_MESSAGES))
        app.add_handler(CommandHandler("recent", self._cmd_recent, filters=NEW_MESSAGES))
        app.add_handler(CommandHandler("search", self._cmd_search, filters=NEW_MESSAGES))
        app.add_handler(CommandHandler("retry", self._cmd_retry, filters=NEW_MESSAGES))
        app.add_handler(CommandHandler("export", self._cmd_export, filters=NEW_MESSAGES))
        app.add_handler(CommandHandler("categories", self._cmd_categories, filters=NEW_MESSAGES))
        app.add_handler(CommandHandler("suggest", self._cmd_suggest, filters=NEW_MESSAGES))
        app.add_handler(CommandHandler("backup", self._cmd_backup, filters=NEW_MESSAGES))
        app.add_handler(CommandHandler("web", self._cmd_web, filters=NEW_MESSAGES))
        app.add_handler(CommandHandler("diary", self._cmd_diary, filters=NEW_MESSAGES))
        app.add_handler(CallbackQueryHandler(self._on_callback))
        app.add_handler(MessageHandler(NEW_MESSAGES & (filters.VOICE | filters.AUDIO), self._on_voice))
        app.add_handler(MessageHandler(NEW_MESSAGES & filters.PHOTO, self._on_photo))
        app.add_handler(MessageHandler(NEW_MESSAGES & filters.Document.IMAGE, self._on_image_file))
        app.add_handler(MessageHandler(NEW_MESSAGES & filters.TEXT & ~filters.COMMAND, self._on_text))
        app.add_handler(MessageHandler(NEW_MESSAGES & ~filters.COMMAND, self._on_unsupported))
        app.add_error_handler(self._on_error)

    async def _guard(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not is_allowed(update, self.allowed_user_id):
            raise ApplicationHandlerStop  # 무응답 차단

    # ── 명령어 ──────────────────────────────────

    async def _cmd_start(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        await self.logic.on_start(update.effective_chat.id)

    async def _cmd_today(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        await self.logic.today(update.effective_chat.id)

    async def _cmd_recent(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        await self.logic.recent(update.effective_chat.id)

    async def _cmd_search(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        await self.logic.search(update.effective_chat.id, " ".join(context.args or []))

    async def _cmd_retry(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        await self.logic.retry(update.effective_chat.id)

    async def _cmd_export(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        await self.logic.export(update.effective_chat.id)

    async def _cmd_categories(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        await self.logic.categories(update.effective_chat.id)

    async def _cmd_suggest(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        await self.logic.suggest(update.effective_chat.id)

    async def _cmd_web(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        await self.logic.web(update.effective_chat.id)

    async def _cmd_diary(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        await self.logic.diary(update.effective_chat.id, " ".join(context.args or []))

    async def _cmd_backup(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        await self.logic.backup(update.effective_chat.id, " ".join(context.args or []))

    async def _on_callback(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        query = update.callback_query
        if query.message is None:
            await query.answer()
            return
        notice = await self.logic.on_callback(query.message.chat.id, query.message.message_id, query.data)
        await query.answer(notice)

    # ── 메시지 ──────────────────────────────────

    async def _on_text(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        msg = update.effective_message
        replied = msg.reply_to_message
        bot_reply_id = (
            replied.message_id
            if replied is not None and replied.from_user is not None and replied.from_user.id == self.app.bot.id
            else None
        )
        await self.logic.on_text(msg.chat_id, msg.message_id, msg.text or "", reply_to_bot_message_id=bot_reply_id)

    async def _download(self, msg: Message, file_id: str, file_size: int | None) -> bytes | None:
        if file_size and file_size > MAX_DOWNLOAD_BYTES:
            await self.logic.messenger.send(
                msg.chat_id, "⚠️ 20MB 가 넘는 파일은 텔레그램 봇이 받을 수 없어요.", reply_to=msg.message_id
            )
            return None
        tg_file = await self.app.bot.get_file(file_id)
        return bytes(await tg_file.download_as_bytearray())

    async def _handle_media(
        self, msg: Message, *, file_id: str, file_size: int | None, kind: str, mime: str | None, filename: str | None
    ) -> None:
        group = msg.media_group_id
        self.logic.media_begin(chat_id=msg.chat_id, message_id=msg.message_id, media_group_id=group)
        try:
            data = await self._download(msg, file_id, file_size)
        except Exception:
            self.logic.media_failed(group)
            logger.exception("파일 다운로드 실패")
            await self.logic.messenger.send(
                msg.chat_id, "⚠️ 파일을 받지 못했어요. 잠시 뒤 다시 보내 주세요.", reply_to=msg.message_id
            )
            return
        if data is None:
            self.logic.media_failed(group)
            return
        await self.logic.on_media(
            msg.chat_id, msg.message_id, data, kind=kind, mime_type=mime, filename=filename,
            caption=msg.caption, media_group_id=group,
        )

    async def _on_voice(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        msg = update.effective_message
        media = msg.voice or msg.audio
        await self._handle_media(
            msg, file_id=media.file_id, file_size=media.file_size, kind="voice",
            mime=media.mime_type or "audio/ogg", filename=getattr(media, "file_name", None),
        )

    async def _on_photo(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        msg = update.effective_message
        photo = msg.photo[-1]  # 가장 큰 해상도
        await self._handle_media(
            msg, file_id=photo.file_id, file_size=photo.file_size, kind="photo", mime="image/jpeg", filename=None,
        )

    async def _on_image_file(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        """'파일로 보내기' 한 사진: 압축되지 않은 원본이라 촬영 시각·GPS 가 남아 있다."""
        msg = update.effective_message
        doc = msg.document
        await self._handle_media(
            msg, file_id=doc.file_id, file_size=doc.file_size, kind="photo",
            mime=doc.mime_type, filename=doc.file_name,
        )

    async def _on_unsupported(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        msg = update.effective_message
        await self.logic.on_unsupported(msg.chat_id, msg.message_id)

    async def _on_error(self, update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
        logger.error("텔레그램 처리 오류", exc_info=context.error)

    # ── 시작 / 종료 ─────────────────────────────

    async def start(self) -> None:
        await self.app.initialize()
        await self.app.start()
        try:
            await self.app.bot.set_my_commands(BOT_COMMANDS)
        except Exception:
            logger.warning("봇 명령어 메뉴 설정 실패 (기능에는 영향 없음)", exc_info=True)
        # 꺼져 있던 동안 온 메시지도 버리지 않고 처리한다 (drop_pending_updates=False)
        await self.app.updater.start_polling(allowed_updates=Update.ALL_TYPES, drop_pending_updates=False)
        logger.info("텔레그램 봇 시작 (@%s)", self.app.bot.username)
        self.monthly.start()

    async def stop(self) -> None:
        await self.monthly.stop()
        self.logic.shutdown()
        if self.app.updater and self.app.updater.running:
            await self.app.updater.stop()
        if self.app.running:
            await self.app.stop()
        await self.app.shutdown()

    async def notify_recovered(self, result: ProcessResult) -> None:
        await self.logic.notify_recovered(result)

    async def deliver_diary(self, diary) -> None:
        """아침 정기 일기: '다시 쓰기' 버튼과 함께 보낸다."""
        await self.logic.send_diary(self.allowed_user_id, diary)
