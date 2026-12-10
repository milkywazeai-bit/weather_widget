"""7.5-1: 카테고리를 DB 에서 관리 (추가·병합·이력), 동적 AI 스키마."""

import json

import pytest

from app.constants import BASE_CATEGORY_NAMES
from app.db.models import NewLifeLog
from app.schemas import schemas_for
from app.services.ai_parser import parse_analysis
from app.services.categories import CategoryRegistry
from app.services.gemini_service import AnalysisRequest, GeminiService
from tests.conftest import KST
from tests.fakes import FakeGeminiClient

REC = "2026-12-10T12:30:00+09:00"


async def save(repo, category="식사", tags=("점심",), text="x", event_time="2026-12-10T12:15:00+09:00"):
    raw = await repo.create_raw_input(source="telegram", input_type="text", recorded_at=REC, raw_text=text)
    (log,) = await repo.save_life_logs(raw.id, [NewLifeLog(
        event_time=event_time, category=category, ai_summary=text, sub_tags=list(tags))])
    return log


@pytest.fixture
async def registry(repo):
    reg = CategoryRegistry(repo)
    await reg.refresh()
    return reg


# ── 기본값 ──────────────────────────────────────


async def test_db_seeded_with_base_seven(repo):
    cats = await repo.list_categories()
    assert [c.name for c in cats] == list(BASE_CATEGORY_NAMES)
    assert all(c.is_base and c.is_active for c in cats)
    assert cats[0].emoji == "🍚" and "점심" in cats[0].description


async def test_seed_runs_once(tmp_path):
    from app.db.database import Database

    path = tmp_path / "x.db"
    for _ in range(2):
        db = Database(path)
        await db.connect()
        async with db.conn.execute("SELECT COUNT(*) FROM categories") as cur:
            assert (await cur.fetchone())[0] == 7
        await db.close()


# ── 추가 ────────────────────────────────────────


async def test_add_category_and_use_it(repo, registry):
    golf = await repo.add_category(name="골프", emoji="⛳", description="라운딩, 스크린골프, 연습장")
    assert golf.is_active and not golf.is_base and golf.sort_order == 7
    await registry.refresh()
    assert registry.names[-1] == "골프"
    log = await save(repo, category="골프", tags=("골프",))
    assert log.category == "골프"
    with pytest.raises(ValueError):
        await repo.add_category(name="골프", emoji="⛳", description="중복")


async def test_unknown_category_rejected_by_db(repo):
    with pytest.raises(ValueError):
        await save(repo, category="골프")  # 아직 없는 카테고리


# ── 병합 (줄이기) ───────────────────────────────


async def test_merge_moves_logs_and_keeps_history(repo, registry):
    a = await save(repo, category="취미/문화", tags=("독서",))
    b = await save(repo, category="취미/문화", tags=("영화",))
    await repo.soft_delete_life_log(b.id)  # 삭제된 기록도 함께 옮겨야 되돌리기가 안전
    other = await save(repo, category="식사")

    moved = await repo.merge_category("취미/문화", "감정/생각")
    assert moved == 2

    moved_log = await repo.get_life_log(a.id)
    assert moved_log.category == "감정/생각"
    (history,) = moved_log.extra_metadata["category_history"]
    assert history["from"] == "취미/문화" and history["to"] == "감정/생각"
    assert (await repo.get_life_log(b.id, include_deleted=True)).category == "감정/생각"
    assert (await repo.get_life_log(other.id)).category == "식사"

    hobby = await repo.get_category("취미/문화")
    assert not hobby.is_active and hobby.merged_into == "감정/생각"  # 지우지 않고 어디로 갔는지 기록
    await registry.refresh()
    assert "취미/문화" not in registry.names
    assert registry.resolve("취미/문화") == "감정/생각"
    with pytest.raises(ValueError):
        await save(repo, category="취미/문화")  # 숨긴 카테고리로는 새로 저장 불가


async def test_merge_chain_follows_latest(repo, registry):
    await repo.add_category(name="골프", emoji="⛳", description="골프")
    await repo.merge_category("골프", "운동/신체")
    await repo.merge_category("운동/신체", "감정/생각")
    assert (await repo.get_category("골프")).merged_into == "감정/생각"
    await registry.refresh()
    assert registry.resolve("골프") == "감정/생각"


async def test_merge_guards(repo):
    with pytest.raises(ValueError, match="안전망"):
        await repo.merge_category("기타/메모", "식사")
    with pytest.raises(ValueError):
        await repo.merge_category("식사", "식사")
    with pytest.raises(ValueError):
        await repo.merge_category("없음", "식사")
    with pytest.raises(ValueError):
        await repo.merge_category("식사", "없음")


async def test_readd_merged_category_reactivates(repo):
    await repo.add_category(name="골프", emoji="⛳", description="골프")
    await repo.merge_category("골프", "운동/신체")
    again = await repo.add_category(name="골프", emoji="🏌️", description="다시")
    assert again.is_active and again.merged_into is None and again.emoji == "🏌️"


# ── 태그로 옮기기 / 통계 ────────────────────────


async def test_move_logs_by_tags(repo):
    g1 = await save(repo, category="운동/신체", tags=("골프", "라운딩"))
    g2 = await save(repo, category="소비/장소", tags=("#스크린골프",))
    old = await save(repo, category="운동/신체", tags=("골프",), event_time="2025-01-01T09:00:00+09:00")
    run = await save(repo, category="운동/신체", tags=("러닝",))
    await repo.add_category(name="골프", emoji="⛳", description="골프")

    assert await repo.count_logs_with_tags(["골프", "스크린골프"]) == 3
    moved = await repo.move_logs_by_tags(["골프", "스크린골프"], "골프", since="2026-01-01T00:00:00+09:00")
    assert moved == 2
    assert (await repo.get_life_log(g1.id)).category == "골프"
    assert (await repo.get_life_log(g2.id)).category == "골프"
    assert (await repo.get_life_log(old.id)).category == "운동/신체"  # 기간 밖
    assert (await repo.get_life_log(run.id)).category == "운동/신체"  # 태그 불일치
    assert (await repo.get_life_log(g1.id)).extra_metadata["category_history"][0]["from"] == "운동/신체"
    with pytest.raises(ValueError):
        await repo.move_logs_by_tags(["x"], "없는카테고리")


async def test_tag_stats_and_counts(repo):
    for _ in range(3):
        await save(repo, category="운동/신체", tags=("골프", "운동"))
    await save(repo, category="식사", tags=("골프",))
    stats = await repo.tag_stats()
    assert stats[0] == ("골프", "운동/신체", 3)
    assert ("골프", "식사", 1) in stats
    assert await repo.category_counts() == {"운동/신체": 3, "식사": 1}


# ── 레지스트리 · 정리 ───────────────────────────


async def test_registry_normalize_follows_merges(repo, registry):
    await repo.add_category(name="골프", emoji="⛳", description="골프")
    await repo.merge_category("취미/문화", "감정/생각")
    await registry.refresh()
    assert registry.normalize("골프") == "골프"
    assert registry.normalize("취미/문화") == "감정/생각"  # 병합된 이름
    assert registry.normalize("독서") == "감정/생각"  # 별칭 → 기본 카테고리 → 병합된 곳
    assert registry.normalize("운동") == "운동/신체"
    assert registry.normalize("우주") == "기타/메모"
    assert registry.emoji("골프") == "⛳" and registry.emoji("없음") == "•"


def test_static_registry_matches_base():
    reg = CategoryRegistry.static_base()
    assert reg.names == list(BASE_CATEGORY_NAMES)
    assert "1. 식사:" in reg.guide()


# ── AI 스키마·프롬프트가 현재 목록을 따른다 ─────


def test_schema_enum_follows_categories():
    schema = schemas_for(("식사", "골프", "기타/메모")).analysis.model_json_schema()
    assert schema["$defs"]["AIEntry"]["properties"]["category"]["enum"] == ["식사", "골프", "기타/메모"]


async def test_gemini_uses_current_categories(repo, registry):
    await repo.add_category(name="골프", emoji="⛳", description="라운딩, 스크린골프")
    await repo.merge_category("취미/문화", "감정/생각")
    await registry.refresh()
    client = FakeGeminiClient({"entries": [{"event_time": REC, "category": "골프", "ai_summary": "라운딩"}]})
    svc = GeminiService(client, model="m", tz=KST, categories=registry)
    result = await svc.analyze(AnalysisRequest(recorded_at=REC, input_type="text", text="골프 라운딩"))
    assert result.entries[0].category == "골프"

    config = client.calls[0]["config"]
    assert "골프: 라운딩, 스크린골프" in config.system_instruction
    assert "취미/문화" not in config.system_instruction
    enum = config.response_schema.model_json_schema()["$defs"]["AIEntry"]["properties"]["category"]["enum"]
    assert "골프" in enum and "취미/문화" not in enum


def test_parser_uses_registry():
    reg = CategoryRegistry.static_base()
    text = json.dumps({"entries": [{"event_time": REC, "category": "쇼핑", "ai_summary": "x"}]}, ensure_ascii=False)
    assert parse_analysis(text, tz=KST, fallback_time=REC, categories=reg).entries[0].category == "소비/장소"


# ── 루틴 ────────────────────────────────────────


async def test_routine_category_follows_merge(services):
    from app.config import Routine

    await services.repo.merge_category("식사", "소비/장소")
    await services.categories.refresh()
    result = await services.ingestion.record_routine(Routine(label="☕", text="커피", category="식사"))
    assert result.logs[0].category == "소비/장소"


async def test_routine_unknown_category_goes_to_ai(services, fake_gemini):
    from app.config import Routine

    fake_gemini.models.responses.append({"entries": [{"event_time": REC, "category": "운동/신체", "ai_summary": "골프"}]})
    result = await services.ingestion.record_routine(Routine(label="⛳", text="골프", category="골프"), wait=True)
    assert result.ok and result.logs[0].category == "운동/신체"
    assert len(fake_gemini.calls) == 1


# ── API ─────────────────────────────────────────


async def test_api_categories_endpoint(services):
    import httpx

    from app.server import create_app

    await services.repo.merge_category("취미/문화", "감정/생각")
    await services.categories.refresh()
    app = create_app(services=services)
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as client:
            active = (await client.get("/api/v1/categories", headers={"X-API-Key": "k"})).json()
            assert "취미/문화" not in [c["name"] for c in active]
            every = (await client.get("/api/v1/categories?include_inactive=true", headers={"X-API-Key": "k"})).json()
            hobby = next(c for c in every if c["name"] == "취미/문화")
            assert hobby["merged_into"] == "감정/생각"
            # 숨겨진 카테고리로 과거 기록 조회는 가능, 새로 지정은 불가
            assert (await client.get("/api/v1/logs?category=취미/문화", headers={"X-API-Key": "k"})).status_code == 200
