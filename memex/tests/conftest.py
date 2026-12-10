import itertools

import pytest

from app.db.database import Database
from app.db.repository import Repository
from app.timeutil import get_tz

KST = get_tz("Asia/Seoul")


@pytest.fixture
async def db(tmp_path):
    database = Database(tmp_path / "memex.db")
    await database.connect()
    yield database
    await database.close()


@pytest.fixture
def clock():
    """호출할 때마다 1분씩 흐르는 가짜 시계 (updated_at 검증용)."""
    counter = itertools.count()
    return lambda: f"2026-12-10T12:{next(counter) % 60:02d}:00+09:00"


@pytest.fixture
async def repo(db, clock):
    return Repository(db, KST, clock=clock)


# ── 서비스 묶음 (봇·API 테스트 공용) ─────────────

from app.config import Settings  # noqa: E402
from app.server import AppServices  # noqa: E402
from app.services.categories import CategoryRegistry  # noqa: E402
from app.services.gemini_service import GeminiService  # noqa: E402
from app.services.ingestion_service import IngestionService  # noqa: E402
from app.services.media_storage import MediaStorage  # noqa: E402
from tests.fakes import FakeGeminiClient  # noqa: E402

ALLOWED_USER = 42


@pytest.fixture
def fake_gemini():
    return FakeGeminiClient()


@pytest.fixture
def app_settings(tmp_path, monkeypatch):
    import json

    monkeypatch.delenv("ROUTINES", raising=False)
    routines = tmp_path / "routines.json"
    routines.write_text(json.dumps([
        {"label": "☕ 모닝커피", "text": "모닝커피 마심", "category": "식사", "tags": ["커피"]},
        {"label": "🚶 산책", "text": "산책함"},
    ], ensure_ascii=False), encoding="utf-8")
    return Settings(
        _env_file=None, telegram_bot_token="123456:TEST-TOKEN", allowed_telegram_user_id=ALLOWED_USER,
        api_secret_key="k", database_path=tmp_path / "m.db", media_dir=tmp_path / "media", routines_path=routines,
        diary_hour=-1,  # 테스트 중 실제 시계로 정기 일기가 돌지 않게
    )


@pytest.fixture
async def services(db, app_settings, fake_gemini):
    repo = Repository(db, KST)
    media = MediaStorage(app_settings.media_dir)
    categories = CategoryRegistry(repo)
    await categories.refresh()
    gemini = GeminiService(fake_gemini, model="m", tz=KST, categories=categories)
    ingestion = IngestionService(repo, media, gemini, KST, categories=categories)
    svc = AppServices(settings=app_settings, db=db, repo=repo, media=media, gemini=gemini, ingestion=ingestion,
                      categories=categories)
    yield svc
    await ingestion.shutdown(timeout=1)
