"""하루 일기: 파싱, 프롬프트, 저장·재사용 규칙, 정기 전송, /diary, API."""

from datetime import date

import httpx
import pytest

from app.bot.keyboards import diary_keyboard, parse_diary_callback
from app.bot.logic import BotLogic
from app.server import create_app
from app.services import prompts
from app.services.ai_parser import AIResponseError, parse_diary
from app.services.diary_service import format_diary, parse_diary_arg
from app.services.gemini_service import AIError
from tests.conftest import KST
from tests.fakes import FakeMessenger

CHAT = 42
DAY = date(2026, 12, 9)
PARAS = ["불판 위로 김이 올랐다. 민수가 웃었다.", "결혼한다고 했다. 잔을 내려놓았다. 한참 웃었다.", "돌아오는 길에 첫눈이 왔다. 손끝이 시렸다."]
LINES = PARAS  # 일기 응답의 문단 목록
DIARY = {"title": "불판 너머의 웃음", "paragraphs": PARAS}


def entry(**kw):
    base = {"event_time": "2026-12-09T19:00:00+09:00", "category": "식사", "ai_summary": "친구와 삼겹살 저녁",
            "sub_tags": ["저녁"], "people": ["친구"], "items": ["삼겹살"], "mood_score": None}
    base.update(kw)
    return base


async def add(services, fake_gemini, text="친구랑 삼겹살 먹었다", **kw):
    fake_gemini.models.responses.append({"raw_transcript": None, "entries": [entry(**kw)]})
    raw = await services.ingestion.create_input(source="telegram", input_type="text", text=text)
    await services.ingestion.process(raw.id)


@pytest.fixture
def fixed_today(services, monkeypatch):
    """서비스가 보는 '오늘'을 2026-12-10 으로 고정."""
    monkeypatch.setattr(services.repo, "now", lambda: "2026-12-10T08:00:00+09:00")
    return date(2026, 12, 10)


# ── 응답 파싱 ────────────────────────────────


def test_parse_diary_paragraphs_cleaned():
    parsed = parse_diary('{"title": "「겨울밤」", "paragraphs": ["첫 문장.\\n둘째  문장.", " ", "셋째. 넷째.", "다섯째."]}')
    assert parsed.title == "겨울밤"
    assert parsed.paragraphs == ["첫 문장. 둘째 문장.", "셋째. 넷째.", "다섯째."]


def test_parse_diary_one_block_is_split_into_paragraphs():
    text = " ".join(f"{i}번째 문장이다." for i in range(1, 8))
    parsed = parse_diary('{"title": "", "paragraphs": ["' + text + '"]}')
    assert parsed.paragraphs == ["1번째 문장이다. 2번째 문장이다. 3번째 문장이다.",
                                 "4번째 문장이다. 5번째 문장이다.", "6번째 문장이다. 7번째 문장이다."]
    assert parsed.title == "오늘의 일기"


def test_parse_diary_old_line_format_grouped():
    import json

    parsed = parse_diary(json.dumps({"title": "t", "lines": [f"{i}." for i in range(1, 9)]}))
    assert parsed.paragraphs == ["1. 2. 3.", "4. 5. 6.", "7. 8."]


@pytest.mark.parametrize("text", ['{"title": "t", "paragraphs": ["한 문장. 두 문장."]}', "[]", "not json"])
def test_parse_diary_rejects_short_or_bad(text):
    with pytest.raises(AIResponseError):
        parse_diary(text)


def test_parse_diary_without_periods_ok():
    long = "마침표 없이 길게 이어지는 문장 " * 4
    parsed = parse_diary('{"title": "t", "paragraphs": ["' + long + '", "' + long + '"]}')
    assert len(parsed.paragraphs) == 2


def test_diary_paragraphs_from_body():
    from app.db.models import Diary

    mk = lambda body: Diary(day="2026-12-09", title="t", body=body, log_count=1, created_at="x", updated_at="x")
    assert mk("가. 나.\n\n다.\n라.").paragraphs == ["가. 나.", "다. 라."]
    assert mk("옛 줄1\n옛 줄2").paragraphs == ["옛 줄1", "옛 줄2"]  # 예전 저장 형식


# ── 프롬프트 ────────────────────────────────


async def test_prompt_has_details_and_own_words(services, fake_gemini, fixed_today):
    await add(services, fake_gemini, mood_label="즐거움", location="동네 고깃집")
    logs = await services.diary.logs_for_day(DAY)
    text = prompts.build_diary_prompt(day=DAY, logs=logs, tz=KST, own_words={logs[0].raw_input_id: "친구랑 삼겹살 먹었다"})
    assert "[날짜] 2026-12-09 (수요일, 12월)" in text
    assert "19:00 [식사] 친구와 삼겹살 저녁 (감정: 즐거움; 장소: 동네 고깃집; 함께: 친구; 관련: 삼겹살)" in text
    assert '직접 쓴 말: "친구랑 삼겹살 먹었다"' in text
    assert "1개, 많아야 2개" in prompts.DIARY_SYSTEM and "고르지 않은 기록은 배경으로도 언급하지 않는다" in prompts.DIARY_SYSTEM
    assert "지어내지 않는다" in prompts.DIARY_SYSTEM


def test_parse_diary_focus():
    parsed = parse_diary('{"focus": ["첫눈", "결혼 소식", "셋째"], "title": "t", "paragraphs": ["1. 2.", "3. 4."]}')
    assert parsed.focus == ["첫눈", "결혼 소식"]


# ── 저장·재사용 규칙 ─────────────────────────


async def test_write_saves_and_reuses(services, fake_gemini, fixed_today):
    await add(services, fake_gemini)
    fake_gemini.models.responses.append(DIARY)
    diary, new = await services.diary.write(DAY)
    assert new and diary.title == "불판 너머의 웃음" and diary.paragraphs == PARAS and diary.log_count == 1
    call = fake_gemini.calls[-1]
    assert call["config"].system_instruction == prompts.DIARY_SYSTEM
    assert "친구랑 삼겹살 먹었다" in call["contents"][0]  # 사용자가 쓴 원문도 전달

    # 기록이 그대로면 AI 를 다시 부르지 않음
    calls = len(fake_gemini.calls)
    again, new = await services.diary.write(DAY)
    assert not new and again.body == diary.body and len(fake_gemini.calls) == calls


async def test_write_again_when_logs_change_or_forced(services, fake_gemini, fixed_today):
    await add(services, fake_gemini)
    fake_gemini.models.responses.append(DIARY)
    await services.diary.write(DAY)

    await add(services, fake_gemini, text="밤 산책", event_time="2026-12-09T22:00:00+09:00", ai_summary="밤 산책")
    fake_gemini.models.responses.append({"title": "두 번째", "paragraphs": PARAS})
    diary, new = await services.diary.write(DAY)
    assert new and diary.title == "두 번째" and diary.log_count == 2

    fake_gemini.models.responses.append({"title": "세 번째", "paragraphs": PARAS})
    diary, new = await services.diary.write(DAY, force=True)
    assert new and diary.title == "세 번째"
    assert (await services.repo.get_diary("2026-12-09")).title == "세 번째"  # 하루 1편, 덮어씀


async def test_write_no_logs(services, fixed_today):
    assert await services.diary.write(DAY) == (None, False)


async def test_write_without_ai_key(services, fake_gemini, fixed_today):
    await add(services, fake_gemini)
    services.diary.gemini = None
    with pytest.raises(AIError):
        await services.diary.write(DAY)


async def test_deleted_logs_not_used(services, fake_gemini, fixed_today):
    await add(services, fake_gemini)
    (log,) = await services.diary.logs_for_day(DAY)
    await services.repo.soft_delete_life_log(log.id)
    assert await services.diary.write(DAY) == (None, False)


def test_format_diary():
    from app.db.models import Diary

    d = Diary(day="2026-12-09", title="겨울밤", body="첫 문단.\n\n둘째 문단.", log_count=1, created_at="x", updated_at="x")
    assert format_diary(d) == "📖 2026년 12월 9일 수요일\n\n「겨울밤」\n\n첫 문단.\n\n둘째 문단."


# ── 아침 정기 전송 ───────────────────────────


async def test_scheduled_sends_yesterday(services, fake_gemini, fixed_today):
    await add(services, fake_gemini)
    fake_gemini.models.responses.append(DIARY)
    notes, delivered = [], []

    async def notify(text):
        notes.append(text)

    async def deliver(diary):
        delivered.append(diary)

    await services.diary.scheduled_run(notify, deliver)
    assert [d.day for d in delivered] == ["2026-12-09"] and notes == []
    await services.diary.scheduled_run(notify)  # 전달 함수가 없으면 글로 알림
    assert notes[0].startswith("📖 2026년 12월 9일 수요일")


async def test_scheduled_skips_empty_day(services, fixed_today):
    notes = []

    async def notify(text):
        notes.append(text)

    await services.diary.scheduled_run(notify)
    assert notes == []


async def test_scheduled_failure_notifies_once_and_raises(services, fake_gemini, fixed_today):
    await add(services, fake_gemini)
    notes = []

    async def notify(text):
        notes.append(text)

    services.diary.gemini = None
    for _ in range(2):
        with pytest.raises(AIError):
            await services.diary.scheduled_run(notify)
    assert len(notes) == 1 and "어제 일기를 쓰지 못했어요" in notes[0]


async def test_daily_task_retries_until_success(services, fake_gemini, fixed_today):
    from app.services.scheduler import DailyTask

    await add(services, fake_gemini)
    sent = []

    async def notify(text):
        sent.append(text)

    task = DailyTask(services.repo, KST, key="diary_day", hour=8, job=lambda: services.diary.scheduled_run(notify))
    fake_gemini.models.responses.append("깨진 응답")
    fake_gemini.models.responses.append("또 깨진 응답")
    assert await task.run_if_due() is False  # 실패 → 표시 안 남김
    fake_gemini.models.responses.append(DIARY)
    assert await task.run_if_due() is True
    assert await task.run_if_due() is False  # 오늘은 끝
    assert sent[-1].startswith("📖 2026년 12월 9일")


# ── /diary 인자 ──────────────────────────────

TODAY = date(2026, 12, 10)


@pytest.mark.parametrize("arg, expected", [
    ("", (None, False)),
    ("다시", (None, True)),
    ("오늘", (TODAY, False)),
    ("어제", (date(2026, 12, 9), False)),
    ("어제 다시", (date(2026, 12, 9), True)),
    ("그제", (date(2026, 12, 8), False)),
    ("12/3", (date(2026, 12, 3), False)),
    ("12.3", (date(2026, 12, 3), False)),
    ("12월 3일", (date(2026, 12, 3), False)),
    ("2025-01-31", (date(2025, 1, 31), False)),
    ("12/31", (date(2025, 12, 31), False)),  # 아직 안 온 날 → 작년
])
def test_parse_diary_arg(arg, expected):
    assert parse_diary_arg(arg, TODAY) == expected


@pytest.mark.parametrize("arg", ["내일모레", "13/40", "2026-02-30", "abc"])
def test_parse_diary_arg_bad(arg):
    with pytest.raises(ValueError):
        parse_diary_arg(arg, TODAY)


def test_diary_callback_roundtrip():
    data = diary_keyboard("2026-12-09").inline_keyboard[0][0].callback_data
    assert parse_diary_callback(data) == "2026-12-09"
    assert parse_diary_callback("y:r:2026-13-01") is None
    assert parse_diary_callback("y:x:2026-12-09") is None


# ── 텔레그램 /diary ──────────────────────────


@pytest.fixture
def messenger():
    return FakeMessenger()


@pytest.fixture
def logic(services, messenger):
    return BotLogic(services, messenger, album_delay=0.05)


async def test_bot_diary_defaults_to_yesterday_when_today_empty(logic, messenger, services, fake_gemini, fixed_today):
    await add(services, fake_gemini)
    fake_gemini.models.responses.append(DIARY)
    await logic.diary(CHAT, "")
    await logic.wait_background()
    assert messenger.sent[-1]["text"] == "✍️ 12월 9일 일기를 쓰는 중이에요…"
    edit = messenger.edited[-1]
    assert edit["text"].startswith("📖 2026년 12월 9일 수요일\n\n「불판 너머의 웃음」")
    assert edit["reply_markup"].inline_keyboard[0][0].callback_data == "y:r:2026-12-09"


async def test_bot_diary_today_when_today_has_logs(logic, messenger, services, fake_gemini, fixed_today):
    await add(services, fake_gemini, event_time="2026-12-10T07:30:00+09:00")
    fake_gemini.models.responses.append(DIARY)
    await logic.diary(CHAT, "")
    await logic.wait_background()
    assert messenger.edited[-1]["text"].startswith("📖 2026년 12월 10일 목요일")


async def test_bot_diary_rewrite_button(logic, messenger, services, fake_gemini, fixed_today):
    await add(services, fake_gemini)
    fake_gemini.models.responses.extend([DIARY, {"title": "다시 쓴 일기", "paragraphs": PARAS}])
    await logic.diary(CHAT, "어제")
    await logic.wait_background()
    msg_id = messenger.edited[-1]["message_id"]
    assert await logic.on_callback(CHAT, msg_id, "y:r:2026-12-09") is None
    await logic.wait_background()
    assert messenger.edited[-2]["text"] == "✍️ 일기를 다시 쓰는 중이에요…"
    assert "「다시 쓴 일기」" in messenger.edited[-1]["text"]
    assert await logic.on_callback(CHAT, msg_id, "y:r:bad") == "알 수 없는 버튼이에요."


async def test_bot_diary_messages(logic, messenger, services, fake_gemini, fixed_today):
    await logic.diary(CHAT, "모레쯤")
    assert "날짜를 알아듣지 못했어요" in messenger.sent[-1]["text"]
    await logic.diary(CHAT, "그제")
    await logic.wait_background()
    assert messenger.edited[-1]["text"] == "📖 12월 8일에는 기록이 없어 쓸 일기가 없어요."
    await add(services, fake_gemini)
    fake_gemini.models.responses.extend(["깨짐", "깨짐"])
    await logic.diary(CHAT, "어제")
    await logic.wait_background()
    assert messenger.edited[-1]["text"].startswith("📖 일기를 쓰지 못했어요: AI 응답을 이해하지 못했어요")


async def test_bot_send_diary_has_button(logic, messenger, services, fake_gemini, fixed_today):
    await add(services, fake_gemini)
    fake_gemini.models.responses.append(DIARY)
    await services.diary.scheduled_run(lambda t: None, lambda d: logic.send_diary(CHAT, d))
    assert messenger.sent[-1]["reply_markup"].inline_keyboard[0][0].text == "🔄 다시 쓰기"


# ── API ─────────────────────────────────────

AUTH = {"X-API-Key": "k"}


@pytest.fixture
async def client(services):
    app = create_app(services=services)
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as c:
            yield c


async def test_api_diary_flow(client, services, fake_gemini, fixed_today, monkeypatch):
    import app.api.routes as routes

    monkeypatch.setattr(routes, "today", lambda tz: date(2026, 12, 10))
    r = await client.get("/api/v1/diary/2026-12-09", headers=AUTH)
    assert r.status_code == 200 and r.json() == {"date": "2026-12-09", "diary": None, "log_count": 0, "stale": False}
    r = await client.post("/api/v1/diary/2026-12-09", headers=AUTH)
    assert r.status_code == 404 and "기록이 없어" in r.json()["detail"]

    await add(services, fake_gemini)
    fake_gemini.models.responses.append(DIARY)
    r = await client.post("/api/v1/diary/2026-12-09", headers=AUTH)
    body = r.json()
    assert r.status_code == 200 and body["diary"]["title"] == "불판 너머의 웃음" and body["log_count"] == 1

    await add(services, fake_gemini, event_time="2026-12-09T22:00:00+09:00")
    r = await client.get("/api/v1/diary/2026-12-09", headers=AUTH)
    assert r.json()["stale"] is True and r.json()["log_count"] == 2

    fake_gemini.models.responses.append({"title": "새로", "paragraphs": PARAS})
    r = await client.post("/api/v1/diary/2026-12-09?force=true", headers=AUTH)
    assert r.json()["diary"]["title"] == "새로" and r.json()["stale"] is False

    assert (await client.post("/api/v1/diary/2026-12-11", headers=AUTH)).status_code == 422  # 미래
    fake_gemini.models.responses.extend(["깨짐", "깨짐"])
    r = await client.post("/api/v1/diary/2026-12-09?force=true", headers=AUTH)
    assert r.status_code == 502


async def test_db_has_diaries_table(db):
    async with db.conn.execute("PRAGMA user_version") as cur:
        assert (await cur.fetchone())[0] == 5
    async with db.conn.execute("SELECT name FROM sqlite_master WHERE name = 'diaries'") as cur:
        assert await cur.fetchone() is not None
