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


async def build_services(settings: Settings) -> AppServices:
    db = Database(settings.database_path)
    await db.connect()
    tz = settings.tz
    repo = Repository(db, tz)
    media = MediaStorage(settings.media_dir)
    gemini = (
        GeminiService(create_client(settings.gemini_api_key), model=settings.gemini_model, tz=tz)
        if settings.gemini_enabled
        else None
    )
    ingestion = IngestionService(repo, media, gemini, tz)
    return AppServices(settings=settings, db=db, repo=repo, media=media, gemini=gemini, ingestion=ingestion)


def create_app(settings: Settings | None = None, services: AppServices | None = None) -> FastAPI:
    """``services`` 를 주면 그대로 쓰고(테스트), 없으면 lifespan 에서 직접 만든다(실행)."""

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        owned = services is None
        svc = services or await build_services(settings or get_settings())
        app.state.services = svc
        for warning in svc.settings.warnings():
            logger.warning(warning)
        if owned:
            await svc.ingestion.recover_pending()
        try:
            yield
        finally:
            await svc.ingestion.shutdown()
            if owned:
                await svc.db.close()

    from app.api.routes import api_router, web_router

    app = FastAPI(title="Memex", version="1.0", lifespan=lifespan)
    app.include_router(api_router)
    app.include_router(web_router)
    return app
