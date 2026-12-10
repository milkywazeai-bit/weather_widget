"""7.5-2: AI 카테고리 제안 → 승인 → 반영, 월간 자동 점검, 텔레그램 버튼."""

from datetime import datetime, timedelta

import pytest

from app.bot.keyboards import parse_suggestion_callback
from app.bot.logic import BotLogic
from app.db.models import NewLifeLog
from app.services.ai_parser import AIResponseError, parse_category_suggestions
from app.services.category_advisor import AdvisorError
from app.services.scheduler import MonthlyTask
from app.timeutil import parse_iso, to_iso
from tests.conftest import KST
from tests.fakes import FakeMessenger

CHAT = 42


def ago(repo, days: float) -> str:
    return to_iso(parse_iso(repo.now(), KST) - timedelta(days=days), KST)


async def add_logs(repo, n, *, category, tags, days=5):
    for i in range(n):
        raw = await repo.create_raw_input(source="telegram", input_type="text", recorded_at=repo.now(), raw_text="x")
        await repo.save_life_logs(raw.id, [NewLifeLog(
            event_time=ago(repo, days + i * 0.1), category=category, ai_summary=f"{tags[0]} {i}", sub_tags=list(tags))])


def golf(**kw):
    item = {"kind": "add", "name": "골프", "target": None, "emoji": "⛳", "description": "라운딩, 스크린골프, 연습장",
            "reason": "최근 60일 골프 기록 20건이 운동/신체에 섞여 있어요.", "match_tags": ["골프", "스크린골프"]}
    item.update(kw)
    return item


def merge(name="취미/문화", target="감정/생각", **kw):
    item = {"kind": "merge", "name": name, "target": target, "emoji": None, "description": None,
            "reason": "최근 60일 동안 1건만 쓰였어요.", "match_tags": []}
    item.update(kw)
    return item


@pytest.fixture
async def busy(services):
    """제안을 받을 만큼 기록이 쌓인 상태: 골프 20건 + 식사 15건 + 취미 1건."""
    repo = services.repo
    await add_logs(repo, 12, category="운동/신체", tags=("골프", "라운딩"))
    await add_logs(repo, 8, category="운동/신체", tags=("스크린골프",))
    await add_logs(repo, 15, category="식사", tags=("점심",))
    await add_logs(repo, 1, category="취미/문화", tags=("독서",))
    # 기본 카테고리를 오래전에 만든 것처럼 (갓 만든 카테고리는 병합 제안 대상이 아님)
    await services.db.conn.execute("UPDATE categories SET created_at = '2025-01-01T00:00:00+00:00'")
    await services.db.conn.commit()
    await services.categories.refresh()
    return services


def answer(fake_gemini, *items):
    fake_gemini.models.responses.append({"suggestions": list(items)})


# ── AI 응답 해석 ────────────────────────────────


def test_parse_suggestions_is_lenient():
    import json

    text = json.dumps({"suggestions": [
        golf(emoji=None, description=None, match_tags=["#골프", "스크린 골프"]),
        merge(),
        {"kind": "merge", "name": "식사", "reason": "x"},  # target 없음 → 버림
        {"kind": "add", "name": "독서", "reason": "x", "match_tags": []},  # 태그 없음 → 버림
        {"kind": "delete", "name": "식사", "reason": "x"},  # 모르는 종류
        "이상한 값",
    ]}, ensure_ascii=False)
    out = parse_category_suggestions(text)
    assert [(s.kind, s.name) for s in out] == [("add", "골프"), ("merge", "취미/문화")]
    assert out[0].match_tags == ["골프", "스크린골프"] and out[0].emoji == "🏷️"
    assert out[0].description == "골프, 스크린골프"
    assert out[1].target == "감정/생각"
    assert parse_category_suggestions('{"suggestions": []}') == []
    with pytest.raises(AIResponseError):
        parse_category_suggestions('{"foo": 1}')


# ── 제안 만들기 ─────────────────────────────────


async def test_no_suggestion_without_enough_logs(services, fake_gemini):
    await add_logs(services.repo, 5, category="식사", tags=("점심",))
    run = await services.advisor.suggest()
    assert run.new == [] and "5건" in run.skipped_reason
    assert fake_gemini.calls == []  # AI 를 부르지도 않음


async def test_no_suggestion_without_ai(busy):
    busy.advisor.gemini = None
    run = await busy.advisor.suggest()
    assert run.new == [] and "AI 키" in run.skipped_reason


async def test_suggest_add_saved_as_pending(busy, fake_gemini):
    answer(fake_gemini, golf())
    run = await busy.advisor.suggest()
    (s,) = run.new
    assert (s.kind, s.name, s.status, s.sample_count) == ("add", "골프", "pending", 20)
    assert run.total_logs == 36

    prompt = fake_gemini.calls[0]["contents"][0]
    assert "골프 · 운동/신체 · 12" in prompt and "스크린골프 · 운동/신체 · 8" in prompt
    assert "- 운동/신체: 20건" in prompt
    assert "[새로 추가할 수 있는 카테고리 수] 5개" in prompt
    assert "보수적" in fake_gemini.calls[0]["config"].system_instruction
    # 카테고리는 아직 그대로 (승인 전)
    assert "골프" not in busy.categories.names


async def test_old_logs_outside_window_ignored(services, fake_gemini):
    await add_logs(services.repo, 40, category="식사", tags=("점심",), days=90)
    run = await services.advisor.suggest()
    assert run.total_logs == 0 and run.skipped_reason


@pytest.mark.parametrize("item, why", [
    (golf(match_tags=["라운딩"]), "근거 12건 < 15"),
    (golf(name="식사", match_tags=["점심"]), "이미 있는 카테고리"),
    (golf(name="아주아주아주긴카테고리이름이다"), "이름이 너무 김"),
    (merge(name="기타/메모", target="식사"), "기타/메모는 병합 불가"),
    (merge(name="식사", target="감정/생각"), "아직 자주 쓰임"),
    (merge(name="없는것", target="식사"), "없는 카테고리"),
    (merge(name="식사", target="식사"), "같은 카테고리"),
])
async def test_code_double_checks_ai(busy, fake_gemini, item, why):
    answer(fake_gemini, item)
    run = await busy.advisor.suggest()
    assert run.new == [], why
    assert await busy.repo.list_suggestions() == []


async def test_recently_created_category_not_merged(busy, fake_gemini):
    await busy.repo.add_category(name="골프", emoji="⛳", description="골프")
    await busy.categories.refresh()
    answer(fake_gemini, merge(name="골프", target="운동/신체"))
    assert (await busy.advisor.suggest()).new == []


async def test_merge_suggestion_for_rarely_used(busy, fake_gemini):
    answer(fake_gemini, merge())
    (s,) = (await busy.advisor.suggest()).new
    assert (s.kind, s.name, s.target, s.sample_count) == ("merge", "취미/문화", "감정/생각", 1)


async def test_rejected_and_pending_not_repeated(busy, fake_gemini):
    answer(fake_gemini, golf(), merge())
    first = (await busy.advisor.suggest()).new
    assert len(first) == 2
    await busy.advisor.reject(first[0].id)

    answer(fake_gemini, golf(), merge())
    assert (await busy.advisor.suggest()).new == []  # 골프는 거절됨, 병합은 대기 중
    prompt = fake_gemini.calls[1]["contents"][0]
    assert "- 추가: 골프" in prompt  # 거절 이력을 AI 에게도 알려 준다


async def test_category_limit(busy, fake_gemini):
    for i in range(5):  # 7 + 5 = 12 (최대)
        await busy.repo.add_category(name=f"추가{i}", emoji="🏷️", description="x")
    answer(fake_gemini, golf())
    assert (await busy.advisor.suggest()).new == []
    assert "[새로 추가할 수 있는 카테고리 수] 0개" in fake_gemini.calls[0]["contents"][0]


# ── 승인 · 거절 · 과거 기록 옮기기 ──────────────


async def test_accept_add_then_move_past(busy, fake_gemini):
    answer(fake_gemini, golf())
    (s,) = (await busy.advisor.suggest()).new
    result = await busy.advisor.accept(s.id)
    assert result.category.name == "골프" and result.movable_count == 20
    assert result.suggestion.status == "accepted"
    # AI 분류 목록에 즉시 반영
    assert "골프" in busy.categories.names
    assert "골프: 라운딩, 스크린골프, 연습장" in busy.categories.guide()

    assert await busy.advisor.move_past(s.id) == 20
    assert (await busy.repo.category_counts())["골프"] == 20
    assert "운동/신체" not in await busy.repo.category_counts()
    with pytest.raises(AdvisorError, match="이미"):
        await busy.advisor.move_past(s.id)
    with pytest.raises(AdvisorError, match="이미"):
        await busy.advisor.accept(s.id)


async def test_accept_add_future_only(busy, fake_gemini):
    answer(fake_gemini, golf())
    (s,) = (await busy.advisor.suggest()).new
    await busy.advisor.accept(s.id)
    await busy.advisor.keep_future_only(s.id)
    assert (await busy.repo.get_suggestion(s.id)).moved_count == 0
    assert "골프" not in await busy.repo.category_counts()  # 과거 기록은 그대로
    with pytest.raises(AdvisorError):
        await busy.advisor.move_past(s.id)


async def test_accept_merge(busy, fake_gemini):
    answer(fake_gemini, merge())
    (s,) = (await busy.advisor.suggest()).new
    result = await busy.advisor.accept(s.id)
    assert result.moved_count == 1
    assert "취미/문화" not in busy.categories.names
    assert busy.categories.normalize("취미/문화") == "감정/생각"


async def test_accept_fails_if_world_changed(busy, fake_gemini):
    answer(fake_gemini, merge())
    (s,) = (await busy.advisor.suggest()).new
    await busy.repo.merge_category("감정/생각", "기타/메모")  # 그사이 대상이 사라짐
    with pytest.raises(AdvisorError, match="반영하지 못했어요"):
        await busy.advisor.accept(s.id)
    assert (await busy.repo.get_suggestion(s.id)).status == "pending"


async def test_overview(busy):
    await busy.repo.merge_category("취미/문화", "감정/생각")
    active, merged = await busy.advisor.overview()
    by_name = {c.name: (total, recent) for c, total, recent in active}
    assert by_name["운동/신체"] == (20, 20) and by_name["감정/생각"] == (1, 1)
    assert [c.name for c in merged] == ["취미/문화"]


# ── 월간 자동 점검 ──────────────────────────────


class StateRepo:
    def __init__(self, now):
        self._now, self.state = now, {}

    def now(self):
        return self._now

    async def get_state(self, key):
        return self.state.get(key)

    async def set_state(self, key, value):
        self.state[key] = value


def test_monthly_due():
    task = MonthlyTask(StateRepo(""), KST, key="k", job=None)
    at = lambda s: datetime.fromisoformat(s)  # noqa: E731
    assert not task.due(at("2026-12-01T08:59:00+09:00"), None)  # 1일 9시 전
    assert task.due(at("2026-12-01T09:00:00+09:00"), None)
    assert task.due(at("2026-12-17T22:00:00+09:00"), "2026-11")  # 서버가 꺼져 있었어도 그달 안에 한다
    assert not task.due(at("2026-12-17T22:00:00+09:00"), "2026-12")


async def test_monthly_runs_once_and_retries_on_failure():
    repo = StateRepo("2026-12-01T10:00:00+09:00")
    calls = []

    async def job():
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("AI 장애")

    task = MonthlyTask(repo, KST, key="k", job=job)
    assert await task.run_if_due() is False  # 실패 → 표시 안 남김
    assert await task.run_if_due() is True
    assert await task.run_if_due() is False  # 이번 달은 끝
    assert repo.state == {"k": "2026-12"} and len(calls) == 2


async def test_monthly_loop_start_stop():
    repo = StateRepo("2026-12-01T10:00:00+09:00")
    calls = []

    async def job():
        calls.append(1)

    task = MonthlyTask(repo, KST, key="k", job=job, check_interval=0.01)
    task.start()
    import asyncio

    await asyncio.sleep(0.05)
    await task.stop()
    assert calls == [1]


async def test_monthly_state_persisted_in_db(repo):
    assert await repo.get_state("x") is None
    await repo.set_state("x", "2026-11")
    await repo.set_state("x", "2026-12")
    assert await repo.get_state("x") == "2026-12"


# ── 텔레그램 ────────────────────────────────────


@pytest.fixture
def messenger():
    return FakeMessenger()


@pytest.fixture
def logic(busy, messenger):
    return BotLogic(busy, messenger, album_delay=0.05)


def buttons(markup):
    return [(b.text, b.callback_data) for row in markup.inline_keyboard for b in row]


def test_parse_suggestion_callback():
    assert parse_suggestion_callback("g:a:3") == ("a", 3)
    for bad in ("g:x:3", "g:a", "g:a:b", "s:1:2", None, ""):
        assert parse_suggestion_callback(bad) is None


async def test_bot_suggest_add_flow(logic, messenger, busy, fake_gemini):
    answer(fake_gemini, golf())
    await logic.suggest(CHAT)
    status = messenger.sent[0]
    assert "살펴보는 중" in status["text"]
    assert "제안 1개" in messenger.edited[0]["text"]
    card = messenger.sent[1]
    assert "⛳ '골프' 카테고리를 새로 만들까요?" in card["text"] and "20건" in card["text"]
    assert buttons(card["reply_markup"]) == [("✅ 추가", "g:a:1"), ("❌ 거절", "g:r:1")]

    # 다른 메시지에서 온 버튼(조작)은 거부
    assert await logic.on_callback(CHAT, 999, "g:a:1") == "이 제안을 찾을 수 없어요."

    notice = await logic.on_callback(CHAT, card["message_id"], "g:a:1")
    assert notice == "✅ '골프' 추가"
    edited = messenger.edited[-1]
    assert "지난 기록 중 태그가 맞는 20건" in edited["text"]
    assert buttons(edited["reply_markup"]) == [("📦 옮기기", "g:m:1"), ("🆕 앞으로만", "g:f:1")]

    assert await logic.on_callback(CHAT, card["message_id"], "g:m:1") == "📦 20건 옮김"
    assert "📦 지난 기록 20건" in messenger.edited[-1]["text"]
    assert await logic.on_callback(CHAT, card["message_id"], "g:m:1") == "이미 처리했어요."
    assert await logic.on_callback(CHAT, card["message_id"], "g:a:1") == "이미 처리한 제안이에요."


async def test_bot_suggest_merge_and_reject(logic, messenger, busy, fake_gemini):
    answer(fake_gemini, merge(), golf())
    await logic.suggest(CHAT)
    merge_card, golf_card = messenger.sent[1], messenger.sent[2]
    assert "🎨 '취미/문화' → 💭 '감정/생각' 로 합칠까요?" in merge_card["text"]
    assert buttons(merge_card["reply_markup"])[0] == ("✅ 합치기", "g:a:1")

    assert await logic.on_callback(CHAT, merge_card["message_id"], "g:a:1") == "✅ 합쳤어요"
    assert "기록 1건을 옮겼어요" in messenger.edited[-1]["text"]
    assert await logic.on_callback(CHAT, golf_card["message_id"], "g:r:2") == "거절했어요"
    assert "다시 하지 않을게요" in messenger.edited[-1]["text"]
    assert messenger.edited[-1]["reply_markup"] is None


async def test_bot_suggest_nothing(logic, messenger, fake_gemini):
    answer(fake_gemini)
    await logic.suggest(CHAT)
    assert "바꿀 게 없어요" in messenger.edited[-1]["text"] and "36건" in messenger.edited[-1]["text"]


async def test_bot_suggest_resends_unanswered(logic, messenger, fake_gemini):
    answer(fake_gemini, golf())
    await logic.suggest(CHAT)
    answer(fake_gemini)
    await logic.suggest(CHAT)
    assert "이전에 답하지 않은 제안 1개" in messenger.edited[-1]["text"]
    resent = messenger.sent[-1]
    assert "골프" in resent["text"]
    # 버튼은 가장 최근 메시지에서만 동작
    assert await logic.on_callback(CHAT, messenger.sent[1]["message_id"], "g:a:1") == "이 제안을 찾을 수 없어요."
    assert await logic.on_callback(CHAT, resent["message_id"], "g:a:1") == "✅ '골프' 추가"


async def test_bot_suggest_ai_error(logic, messenger, fake_gemini):
    fake_gemini.models.responses.append(RuntimeError("down"))
    await logic.suggest(CHAT)
    assert "제안을 만들지 못했어요" in messenger.edited[-1]["text"]


async def test_bot_monthly_is_quiet_when_nothing(logic, messenger, fake_gemini):
    answer(fake_gemini)
    await logic.suggest(CHAT, automatic=True)
    assert messenger.sent == [] and messenger.edited == []

    answer(fake_gemini, golf())
    await logic.suggest(CHAT, automatic=True)
    assert "월간 카테고리 점검" in messenger.sent[0]["text"]
    assert "골프" in messenger.sent[1]["text"]


async def test_bot_categories(logic, messenger, busy):
    await busy.repo.merge_category("취미/문화", "감정/생각")
    await logic.categories(CHAT)
    text = messenger.sent[-1]["text"]
    assert "사용 중 6개 / 최대 12개" in text
    assert "💪 운동/신체 — 전체 20건 · 최근 60일 20건" in text
    assert "🎨 취미/문화 → 감정/생각" in text


def test_bot_commands_registered():
    from app.bot.telegram_bot import BOT_COMMANDS

    names = [c.command for c in BOT_COMMANDS]
    assert "categories" in names and "suggest" in names
