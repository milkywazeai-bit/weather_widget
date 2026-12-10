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
