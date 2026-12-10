"""REST API 테스트 — API 인증은 CLAUDE.md 필수 항목."""

import json

import httpx
import pytest

from app.config import Settings
from app.db.repository import Repository
from app.server import AppServices, create_app
from app.services.categories import CategoryRegistry
from app.services.gemini_service import GeminiService
from app.services.ingestion_service import IngestionService
from app.services.media_storage import MediaStorage
from tests.conftest import KST
from tests.fakes import FakeGeminiClient
from tests.images import jpeg_with_exif

KEY = "test-secret-key"
AUTH = {"X-API-Key": KEY}


def entry(**kw):
    base = {"event_time": "2026-12-10T12:15:00+09:00", "category": "식사", "ai_summary": "점심 칼국수",
            "sub_tags": ["점심", "칼국수"], "people": [], "items": [], "mood_score": None}
    base.update(kw)
    return base


def ok(*entries, transcript=None):
    return {"raw_transcript": transcript, "entries": list(entries) or [entry()]}


@pytest.fixture
def gemini_client():
    return FakeGeminiClient()


@pytest.fixture
def settings(tmp_path, monkeypatch):
    monkeypatch.delenv("ROUTINES", raising=False)
    routines = tmp_path / "routines.json"
    routines.write_text(json.dumps([
        {"label": "☕ 모닝커피", "text": "모닝커피 마심", "category": "식사", "tags": ["커피"]},
        {"label": "🚶 산책", "text": "산책함"},
    ], ensure_ascii=False), encoding="utf-8")
    return Settings(
        _env_file=None, api_secret_key=KEY, database_path=tmp_path / "m.db",
        media_dir=tmp_path / "media", routines_path=routines, diary_hour=-1,
    )


@pytest.fixture
async def svc(db, settings, gemini_client):
    repo = Repository(db, KST)
    media = MediaStorage(settings.media_dir)
    categories = CategoryRegistry(repo)
    await categories.refresh()
    gemini = GeminiService(gemini_client, model="m", tz=KST, categories=categories)
    ingestion = IngestionService(repo, media, gemini, KST, categories=categories)
    return AppServices(settings=settings, db=db, repo=repo, media=media, gemini=gemini, ingestion=ingestion,
                       categories=categories)


@pytest.fixture
async def client(svc):
    app = create_app(services=svc)
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
            yield c


async def add_log(client, gemini_client, *entries, text="칼국수 먹었다"):
    gemini_client.models.responses.append(ok(*entries))
    r = await client.post("/api/v1/logs", json={"text": text, "wait": True}, headers=AUTH)
    assert r.status_code == 201, r.text
    return r.json()["logs"]


# ── 인증 ────────────────────────────────────────

ENDPOINTS = [
    ("POST", "/api/v1/logs"),
    ("GET", "/api/v1/logs"),
    ("GET", "/api/v1/logs/1"),
    ("PATCH", "/api/v1/logs/1"),
    ("DELETE", "/api/v1/logs/1"),
    ("POST", "/api/v1/summary/daily"),
    ("GET", "/api/v1/export"),
    ("GET", "/api/v1/media/2026/12/a.jpg"),
    ("POST", "/api/v1/logs/1/restore"),
    ("GET", "/api/v1/routines"),
    ("GET", "/api/v1/inputs"),
    ("GET", "/api/v1/inputs/1"),
    ("POST", "/api/v1/retry"),
    ("GET", "/api/v1/stats/days?start_date=2026-12-01&end_date=2026-12-10"),
    ("GET", "/api/v1/categories"),
    ("GET", "/api/v1/diary/2026-12-09"),
    ("POST", "/api/v1/diary/2026-12-09"),
]


@pytest.mark.parametrize("method, url", ENDPOINTS)
@pytest.mark.parametrize("headers", [{}, {"X-API-Key": "wrong"}, {"X-API-Key": ""}, {"X-API-Key": KEY + "x"}])
async def test_api_rejects_missing_or_wrong_key(client, method, url, headers):
    r = await client.request(method, url, headers=headers, json={})
    assert r.status_code == 401
    assert "API 키" in r.json()["detail"]


async def test_api_accepts_correct_key(client):
    r = await client.get("/api/v1/logs", headers=AUTH)
    assert r.status_code == 200
    assert r.json() == {"items": [], "total": 0, "page": 1, "size": 50}


async def test_api_disabled_without_secret(svc, client):
    svc.settings.api_secret_key = ""
    r = await client.get("/api/v1/logs", headers={"X-API-Key": ""})
    assert r.status_code == 503


async def test_web_pages_need_no_key(client):
    assert (await client.get("/")).status_code == 200
    assert (await client.get("/healthz")).json() == {"ok": True}


# ── POST /logs ──────────────────────────────────


async def test_create_json_async_returns_202_then_processes(client, svc, gemini_client):
    gemini_client.models.responses.append(ok())
    r = await client.post("/api/v1/logs", json={"text": "칼국수 먹었다", "source": "widget"}, headers=AUTH)
    assert r.status_code == 202
    body = r.json()
    assert body["status"] == "pending"
    assert "접수" in body["message"]
    await svc.ingestion.wait_idle()
    raw = await svc.repo.get_raw_input(body["raw_input_id"])
    assert raw.status == "processed" and raw.source == "widget" and raw.input_type == "text"


async def test_create_json_wait_returns_logs_and_message(client, gemini_client):
    gemini_client.models.responses.append(ok(entry(), entry(category="감정/생각", ai_summary="뿌듯함")))
    r = await client.post("/api/v1/logs", json={"text": "칼국수 먹고 뿌듯", "wait": True}, headers=AUTH)
    assert r.status_code == 201
    body = r.json()
    assert body["status"] == "processed"
    assert len(body["logs"]) == 2
    assert body["message"].startswith("✅ 2개의 기록")


async def test_create_json_wait_ai_failure_keeps_raw(client, svc, gemini_client):
    gemini_client.models.responses.extend([ConnectionError("down")])
    r = await client.post("/api/v1/logs", json={"text": "칼국수", "wait": True}, headers=AUTH)
    assert r.status_code == 202
    body = r.json()
    assert body["status"] == "failed"
    assert "원본은 안전하게 저장" in body["message"]
    assert (await svc.repo.get_raw_input(body["raw_input_id"])).raw_text == "칼국수"


async def test_create_json_with_recorded_at_and_metadata(client, svc, gemini_client):
    gemini_client.models.responses.append(ok())
    r = await client.post(
        "/api/v1/logs",
        json={"text": "걸음 수", "source": "wearable", "recorded_at": "2026-12-09T23:00:00Z",
              "metadata": {"steps": 8123}, "wait": True},
        headers=AUTH,
    )
    raw = await svc.repo.get_raw_input(r.json()["raw_input_id"])
    assert raw.recorded_at == "2026-12-10T08:00:00+09:00"
    assert raw.extra_metadata["client_metadata"] == {"steps": 8123}


@pytest.mark.parametrize(
    "payload",
    [{}, {"text": "   "}, {"text": "x", "source": "telegram"}, {"text": "x", "source": "kakao"}],
)
async def test_create_json_validation(client, payload):
    r = await client.post("/api/v1/logs", json=payload, headers=AUTH)
    assert r.status_code == 422


async def test_create_invalid_json(client):
    r = await client.post("/api/v1/logs", content=b"{broken", headers={**AUTH, "Content-Type": "application/json"})
    assert r.status_code == 422


async def test_create_multipart_photos_like_android_share(client, svc, gemini_client):
    """안드로이드 갤러리 공유(HTTP Shortcuts): 원본 사진 그대로 업로드 → 촬영 시각·GPS 보존."""
    gemini_client.models.responses.append(ok(entry(event_time=None)))
    photo = jpeg_with_exif(taken="2026:12:07 12:15:00")
    r = await client.post(
        "/api/v1/logs",
        data={"text": "가족 점심", "source": "shortcut", "wait": "true"},
        files=[
            ("files", ("IMG_1.jpg", photo, "image/jpeg")),
            ("files", ("IMG_2.jpg", photo, "application/octet-stream")),  # 파일명으로 판단
        ],
        headers=AUTH,
    )
    assert r.status_code == 201, r.text
    (log,) = r.json()["logs"]
    assert log["event_time"] == "2026-12-07T12:15:00+09:00"  # 촬영 시각
    assert len(log["media_paths"]) == 2
    assert "gps" in log["extra_metadata"]["photos"][0]
    raw = await svc.repo.get_raw_input(r.json()["raw_input_id"])
    assert raw.input_type == "photo" and raw.raw_text == "가족 점심" and raw.source == "shortcut"
    assert svc.media.read_bytes(log["media_paths"][0]) == photo  # 원본 그대로 저장


async def test_create_multipart_voice(client, svc, gemini_client):
    gemini_client.models.responses.append(ok(transcript="받아쓰기"))
    r = await client.post(
        "/api/v1/logs", data={"wait": "1"}, files={"file": ("memo.ogg", b"OggS", "audio/ogg")}, headers=AUTH
    )
    assert r.status_code == 201
    raw = await svc.repo.get_raw_input(r.json()["raw_input_id"])
    assert raw.input_type == "voice" and raw.raw_text == "받아쓰기"


async def test_create_multipart_rejects_other_files(client):
    r = await client.post(
        "/api/v1/logs", files={"files": ("doc.pdf", b"%PDF", "application/pdf")}, headers=AUTH
    )
    assert r.status_code == 415


async def test_create_multipart_too_many_files(client):
    files = [("files", (f"{i}.jpg", b"x", "image/jpeg")) for i in range(11)]
    r = await client.post("/api/v1/logs", files=files, headers=AUTH)
    assert r.status_code in (400, 413)


async def test_create_routine_instant(client, gemini_client):
    r = await client.post("/api/v1/logs", json={"routine": "☕ 모닝커피", "source": "widget"}, headers=AUTH)
    assert r.status_code == 201
    (log,) = r.json()["logs"]
    assert log["category"] == "식사" and log["ai_summary"] == "모닝커피 마심"
    assert gemini_client.calls == []


async def test_create_routine_with_ai(client, gemini_client):
    gemini_client.models.responses.append(ok(entry(category="운동/신체", ai_summary="산책")))
    r = await client.post("/api/v1/logs", json={"routine": "🚶 산책", "wait": True}, headers=AUTH)
    assert r.status_code == 201
    assert r.json()["logs"][0]["category"] == "운동/신체"


async def test_create_unknown_routine(client):
    r = await client.post("/api/v1/logs", json={"routine": "없는 버튼"}, headers=AUTH)
    assert r.status_code == 404


# ── GET /logs ───────────────────────────────────


@pytest.fixture
async def three_logs(client, gemini_client):
    await add_log(client, gemini_client, entry(event_time="2026-12-09T19:00:00+09:00", ai_summary="어제 삼겹살",
                                               sub_tags=["삼겹살"]))
    await add_log(client, gemini_client, entry())
    await add_log(client, gemini_client, entry(event_time="2026-12-10T15:00:00+09:00", category="일정/업무",
                                               ai_summary="분기 회의", sub_tags=["회의"]))


async def test_list_filters(client, three_logs):
    async def get(**params):
        r = await client.get("/api/v1/logs", params=params, headers=AUTH)
        assert r.status_code == 200
        return r.json()

    all_ = await get()
    assert all_["total"] == 3
    assert [l["ai_summary"] for l in all_["items"]] == ["분기 회의", "점심 칼국수", "어제 삼겹살"]  # 최신순
    assert (await get(start_date="2026-12-10", end_date="2026-12-10"))["total"] == 2
    assert (await get(end_date="2026-12-09"))["total"] == 1
    assert [l["ai_summary"] for l in (await get(category="일정/업무"))["items"]] == ["분기 회의"]
    assert [l["ai_summary"] for l in (await get(q="삼겹살"))["items"]] == ["어제 삼겹살"]
    page2 = await get(size=2, page=2)
    assert page2["total"] == 3 and len(page2["items"]) == 1


async def test_list_validation(client):
    for params in ({"category": "음식"}, {"start_date": "2026-12-11", "end_date": "2026-12-10"},
                   {"start_date": "어제"}, {"size": 0}):
        assert (await client.get("/api/v1/logs", params=params, headers=AUTH)).status_code == 422


# ── PATCH / DELETE ──────────────────────────────


async def test_patch_log(client, gemini_client):
    (log,) = await add_log(client, gemini_client, entry())
    r = await client.patch(
        f"/api/v1/logs/{log['id']}",
        json={"category": "소비/장소", "sub_tags": ["#칼국수", " 맛집 ", ""], "amount": 12000, "location": None,
              "event_time": "2026-12-10T03:00:00Z"},
        headers=AUTH,
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["category"] == "소비/장소"
    assert body["sub_tags"] == ["칼국수", "맛집"]
    assert body["amount"] == 12000
    assert body["event_time"] == "2026-12-10T12:00:00+09:00"
    assert body["ai_summary"] == log["ai_summary"]


@pytest.mark.parametrize(
    "payload",
    [{"category": "음식"}, {"category": None}, {"ai_summary": "  "}, {"event_time": "어제"},
     {"mood_score": 7}, {"amount": -1}],
)
async def test_patch_validation(client, gemini_client, payload):
    (log,) = await add_log(client, gemini_client, entry())
    r = await client.patch(f"/api/v1/logs/{log['id']}", json=payload, headers=AUTH)
    assert r.status_code == 422


async def test_patch_missing(client):
    assert (await client.patch("/api/v1/logs/999", json={"ai_summary": "x"}, headers=AUTH)).status_code == 404


async def test_delete_is_soft(client, svc, gemini_client):
    (log,) = await add_log(client, gemini_client, entry())
    r = await client.delete(f"/api/v1/logs/{log['id']}", headers=AUTH)
    assert r.status_code == 200 and r.json()["deleted"] is True
    assert (await client.get(f"/api/v1/logs/{log['id']}", headers=AUTH)).status_code == 404
    assert (await client.delete(f"/api/v1/logs/{log['id']}", headers=AUTH)).status_code == 404
    kept = await svc.repo.get_life_log(log["id"], include_deleted=True)
    assert kept.is_deleted  # DB에는 남아 있음


# ── 요약 / 내보내기 / 미디어 ────────────────────


async def test_daily_summary(client, gemini_client, three_logs):
    gemini_client.models.responses.append({"lines": ["하나", "둘", "셋"]})
    r = await client.post("/api/v1/summary/daily", json={"date": "2026-12-10"}, headers=AUTH)
    assert r.status_code == 200
    body = r.json()
    assert body["lines"] == ["하나", "둘", "셋"]
    assert len(body["logs"]) == 2

    empty = await client.post("/api/v1/summary/daily", json={"date": "2020-01-01"}, headers=AUTH)
    assert empty.json()["message"] == "이 날은 기록이 없어요."


async def test_daily_summary_ai_error(client, gemini_client, three_logs):
    gemini_client.models.responses.append(ConnectionError("down"))
    r = await client.post("/api/v1/summary/daily", json={"date": "2026-12-10"}, headers=AUTH)
    assert r.status_code == 502


async def test_export_json_and_markdown(client, three_logs):
    r = await client.get("/api/v1/export", headers=AUTH)
    assert r.status_code == 200
    assert "attachment" in r.headers["content-disposition"]
    data = r.json()
    assert data["life_logs_count"] == 3 and data["raw_inputs_count"] == 3
    assert data["raw_inputs"][0]["raw_text"] == "칼국수 먹었다"

    md = await client.get("/api/v1/export", params={"format": "markdown"}, headers=AUTH)
    text = md.text
    assert text.index("## 2026-12-09 (수)") < text.index("## 2026-12-10 (목)")
    assert "**12:15** `식사` 점심 칼국수" in text
    assert (await client.get("/api/v1/export", params={"format": "xml"}, headers=AUTH)).status_code == 422


async def test_media_download_and_traversal(client, svc):
    rel = svc.media.save_bytes(b"jpeg", when=__import__("datetime").datetime(2026, 12, 10), ext=".jpg")
    r = await client.get("/api/v1/" + rel, headers=AUTH)
    assert r.status_code == 200 and r.content == b"jpeg"
    assert r.headers["content-type"] == "image/jpeg"
    for bad in ("../m.db", "2026/../../m.db", "2026/12/none.jpg", "..%2F..%2Fm.db"):
        assert (await client.get(f"/api/v1/media/{bad}", headers=AUTH)).status_code == 404
