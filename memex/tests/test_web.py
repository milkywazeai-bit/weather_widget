"""8단계: 웹 타임라인 화면과 그 화면이 쓰는 API."""

import re

from app.api.routes import WEB_DIR
from tests.test_api import AUTH, add_log, client, entry, gemini_client, settings, svc  # noqa: F401


# ── 화면 파일 ───────────────────────────────────


async def test_index_served_with_strict_headers(client):
    r = await client.get("/")
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("text/html")
    assert "<title>나날</title>" in r.text
    csp = r.headers["content-security-policy"]
    assert "default-src 'self'" in csp and "connect-src 'self'" in csp and "frame-ancestors 'none'" in csp
    assert r.headers["referrer-policy"] == "no-referrer"
    assert r.headers["x-content-type-options"] == "nosniff"


def test_page_loads_nothing_external():
    """개인 기록 화면: 외부 스크립트·CSS·폰트·이미지를 하나도 부르지 않는다."""
    html = (WEB_DIR / "index.html").read_text(encoding="utf-8")
    assert not re.search(r"""(src|href)\s*=\s*["']https?://""", html)
    assert "@import" not in html
    assert "innerHTML" not in html  # 기록 내용은 항상 글자로만 넣는다 (스크립트 삽입 방지)


def test_page_uses_only_existing_endpoints():
    html = (WEB_DIR / "index.html").read_text(encoding="utf-8")
    used = set(re.findall(r'api\(\s*[`"]/([a-z]+)', html))
    assert used == {"logs", "categories", "routines", "inputs", "stats", "retry", "summary", "export", "media", "backup", "diary"}


# ── 화면용 API ──────────────────────────────────


async def test_restore_after_delete(client, gemini_client):
    (log,) = await add_log(client, gemini_client)
    assert (await client.delete(f"/api/v1/logs/{log['id']}", headers=AUTH)).status_code == 200
    assert (await client.get(f"/api/v1/logs/{log['id']}", headers=AUTH)).status_code == 404
    r = await client.post(f"/api/v1/logs/{log['id']}/restore", headers=AUTH)
    assert r.status_code == 200 and r.json()["is_deleted"] is False
    assert (await client.get("/api/v1/logs", headers=AUTH)).json()["total"] == 1
    assert (await client.post("/api/v1/logs/999/restore", headers=AUTH)).status_code == 404


async def test_routines(client):
    r = await client.get("/api/v1/routines", headers=AUTH)
    assert r.json() == [
        {"label": "☕ 모닝커피", "text": "모닝커피 마심", "category": "식사"},
        {"label": "🚶 산책", "text": "산책함", "category": None},
    ]


async def test_inputs_and_retry(client, svc, gemini_client):
    gemini_client.models.responses.append("깨진 응답")
    gemini_client.models.responses.append("또 깨짐")
    r = await client.post("/api/v1/logs", json={"text": "ㅇㅇ", "wait": True}, headers=AUTH)
    raw_id = r.json()["raw_input_id"]
    body = (await client.get("/api/v1/inputs", headers=AUTH)).json()
    assert body["pending"] == []
    (failed,) = body["failed"]
    assert failed["id"] == raw_id and failed["raw_text"] == "ㅇㅇ" and failed["error_message"]

    one = (await client.get(f"/api/v1/inputs/{raw_id}", headers=AUTH)).json()
    assert one["status"] == "failed"
    assert (await client.get("/api/v1/inputs/999", headers=AUTH)).status_code == 404

    gemini_client.models.responses.append({"entries": [entry(ai_summary="다시 분류됨")]})
    r = (await client.post("/api/v1/retry", headers=AUTH)).json()
    assert r["count"] == 1 and r["raw_input_ids"] == [raw_id]
    await svc.ingestion.wait_idle()
    assert (await client.get("/api/v1/inputs", headers=AUTH)).json() == {"pending": [], "failed": []}
    assert (await client.post("/api/v1/retry", headers=AUTH)).json()["count"] == 0


async def test_input_shows_original_text_of_log(client, gemini_client):
    (log,) = await add_log(client, gemini_client, text="점심에 칼국수 먹었어")
    raw = (await client.get(f"/api/v1/inputs/{log['raw_input_id']}", headers=AUTH)).json()
    assert raw["raw_text"] == "점심에 칼국수 먹었어" and raw["status"] == "processed"


async def test_day_counts(client, gemini_client):
    await add_log(client, gemini_client,
                  entry(event_time="2026-12-09T23:59:00+09:00"), entry(event_time="2026-12-10T00:01:00+09:00"),
                  entry(event_time="2026-12-10T12:00:00+09:00"))
    logs = await add_log(client, gemini_client, entry(event_time="2026-12-08T08:00:00+09:00"))
    await client.delete(f"/api/v1/logs/{logs[0]['id']}", headers=AUTH)  # 삭제한 기록은 세지 않음
    r = await client.get("/api/v1/stats/days?start_date=2026-12-01&end_date=2026-12-10", headers=AUTH)
    assert r.json() == [{"date": "2026-12-09", "count": 1}, {"date": "2026-12-10", "count": 2}]
    r = await client.get("/api/v1/stats/days?start_date=2026-12-10&end_date=2026-12-10", headers=AUTH)
    assert r.json() == [{"date": "2026-12-10", "count": 2}]


async def test_day_counts_validates_range(client):
    bad = ["start_date=2026-12-10&end_date=2026-12-01", "start_date=2024-01-01&end_date=2026-12-01", "start_date=x&end_date=y"]
    for q in bad:
        assert (await client.get(f"/api/v1/stats/days?{q}", headers=AUTH)).status_code == 422
