"""앱 조립: 설정 → DB → 서비스 → FastAPI (lifespan).

텔레그램 봇도 6단계부터 이 lifespan 안에서 같은 이벤트 루프로 함께 켜지고 꺼진다.
"""

from __future__ import annotations

import logging
from contextlib import asynccontextmanager
from dataclasses import dataclass

from fastapi import FastAPI

from app.config import Settings, get_settings
from app.db.database import Database
from app.db.repository import Repository
from app.services.categories import CategoryRegistry
from app.services.backup_service import BackupService
from app.services.category_advisor import CategoryAdvisor
from app.services.diary_service import DiaryService
from app.services.gemini_service import GeminiService, create_client
from app.services.ingestion_service import IngestionService
from app.services.media_storage import MediaStorage

logger = logging.getLogger(__name__)


@dataclass
class AppServices:
    """웹·API·봇이 함께 쓰는 객체 묶음 (하나씩만 만들어 공유)."""

    settings: Settings
    db: Database
    repo: Repository
    media: MediaStorage
    gemini: GeminiService | None
    ingestion: IngestionService
    categories: CategoryRegistry
    advisor: CategoryAdvisor | None = None  # 비워 두면 자동으로 만든다
    backup: BackupService | None = None  # 구글 드라이브 설정이 있을 때만
    diary: DiaryService | None = None  # 비워 두면 자동으로 만든다

    def __post_init__(self) -> None:
        if self.advisor is None:
            self.advisor = CategoryAdvisor(self.repo, self.categories, self.gemini, self.settings.tz)
        if self.diary is None:
            self.diary = DiaryService(self.repo, self.gemini, self.settings.tz)


async def build_services(settings: Settings) -> AppServices:
    db = Database(settings.database_path)
    await db.connect()
    tz = settings.tz
    repo = Repository(db, tz)
    media = MediaStorage(settings.media_dir)
    categories = CategoryRegistry(repo)
    await categories.refresh()
    gemini = (
        GeminiService(
            create_client(settings.gemini_api_key), model=settings.gemini_model, tz=tz, categories=categories
        )
        if settings.gemini_enabled
        else None
    )
    ingestion = IngestionService(repo, media, gemini, tz, categories=categories)
    return AppServices(
        settings=settings, db=db, repo=repo, media=media, gemini=gemini, ingestion=ingestion, categories=categories,
        backup=make_backup(settings, repo, db) if settings.drive_enabled else None,
    )


def make_backup(settings: Settings, repo: Repository, db: Database) -> BackupService:
    import httpx

    from app.services.google_auth import GoogleAuth

    http = httpx.AsyncClient(timeout=httpx.Timeout(120, connect=20))
    auth = GoogleAuth(
        settings.google_client_id, settings.google_client_secret, settings.google_token_file, http=http
    )
    return BackupService(
        repo=repo, db=db, media_dir=settings.media_dir, auth=auth, http=http, tz=settings.tz,
        folder_name=settings.drive_folder_name,
    )


def create_app(settings: Settings | None = None, services: AppServices | None = None) -> FastAPI:
    """``services`` 를 주면 그대로 쓰고(테스트), 없으면 lifespan 에서 직접 만든다(실행)."""

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        owned = services is None
        svc = services or await build_services(settings or get_settings())
        app.state.services = svc
        for warning in svc.settings.warnings():
            logger.warning(warning)

        bot = None
        if svc.settings.telegram_enabled:
            from app.bot.telegram_bot import TelegramBot

            try:
                bot = TelegramBot(svc)
                await bot.start()
            except Exception:
                # 토큰 오류·네트워크 문제가 있어도 웹·API 는 계속 동작하게 한다
                logger.exception("텔레그램 봇을 시작하지 못했어요. TELEGRAM_BOT_TOKEN 과 인터넷 연결을 확인하세요.")
                bot = None
        app.state.bot = bot

        async def notify(text: str) -> None:
            """나에게 텔레그램으로 알림 (봇이 없으면 기록만)."""
            if bot is None:
                logger.info("알림 (텔레그램 꺼짐): %s", text)
                return
            try:
                await bot.logic.messenger.send(svc.settings.allowed_telegram_user_id, text)
            except Exception:
                logger.warning("텔레그램 알림 실패: %s", text, exc_info=True)

        app.state.notify = notify
        daily_backup = None
        if svc.backup is not None:
            from app.services.scheduler import DailyTask

            daily_backup = DailyTask(
                svc.repo, svc.settings.tz, key="drive_backup_day", hour=svc.settings.backup_hour,
                job=lambda: svc.backup.scheduled_run(notify),
            )
            daily_backup.start()
            if not svc.backup.connected:
                logger.warning("구글 드라이브가 아직 연결되지 않았어요. 텔레그램 /backup 또는 웹 메뉴에서 연결하세요.")

        daily_diary = None
        if svc.gemini is not None and svc.settings.diary_hour >= 0:
            from app.services.scheduler import DailyTask

            daily_diary = DailyTask(
                svc.repo, svc.settings.tz, key="diary_day", hour=svc.settings.diary_hour,
                job=lambda: svc.diary.scheduled_run(notify, bot.deliver_diary if bot else None),
            )
            daily_diary.start()

        if owned:
            await svc.ingestion.recover_pending(on_done=bot.notify_recovered if bot else None)
        try:
            yield
        finally:
            if daily_diary is not None:
                await daily_diary.stop()
            if daily_backup is not None:
                await daily_backup.stop()
            if svc.backup is not None:
                await svc.backup.shutdown()
            if bot is not None:
                await bot.stop()
            await svc.ingestion.shutdown()
            if owned:
                if svc.backup is not None:
                    await svc.backup.http.aclose()
                await svc.db.close()

    from app.api.routes import api_router, web_router

    app = FastAPI(title="나날", version="1.0", lifespan=lifespan)
    app.include_router(api_router)
    app.include_router(web_router)
    return app
