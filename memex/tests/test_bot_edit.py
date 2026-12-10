"""7단계: 인라인 버튼(카테고리 변경·삭제), 답장 수정, /search, /retry, /export."""

import json

import pytest

from app.bot.keyboards import BTN_TODAY, parse_callback
from app.bot.logic import BotLogic
from tests.fakes import FakeMessenger

CHAT = 42


def entry(**kw):
    base = {"event_time": "2026-12-10T12:15:00+09:00", "category": "식사", "ai_summary": "점심으로 칼국수 식사",
            "sub_tags": ["점심", "칼국수"], "people": [], "items": [], "mood_score": None, "mood_label": None,
            "location": None, "amount": None}
    base.update(kw)
    return base


def ok(*entries):
    return {"raw_transcript": None, "entries": list(entries) or [entry()]}


@pytest.fixture
def messenger():
    return FakeMessenger()


@pytest.fixture
def logic(services, messenger):
    return BotLogic(services, messenger, album_delay=0.05)


async def record(logic, services, fake_gemini, *entries, text="칼국수 먹었다", message_id=7):
    """기록 하나를 만들고 (확인 메시지 id, 기록들)을 돌려준다."""
    fake_gemini.models.responses.append(ok(*entries))
    await logic.on_text(CHAT, message_id, text)
    await services.ingestion.wait_idle()
    bot_msg = logic.messenger.edited[-1]["message_id"]
    return bot_msg, await services.repo.get_life_logs_by_bot_message(bot_msg)


def buttons(markup):
    return [[(b.text, b.callback_data) for b in row] for row in markup.inline_keyboard]


# ── 버튼 데이터 ─────────────────────────────────


@pytest.mark.parametrize(
    "data, expected",
    [("c:12", ("c", 12, None)), ("s:12:6", ("s", 12, 6)), ("d:3", ("d", 3, None)), ("u:3", ("u", 3, None)),
     ("b:3", ("b", 3, None)), ("s:12:99", ("s", 12, 99)), ("s:12", None), ("c:12:1", None), ("x:1", None),
     ("c:abc", None), ("", None), (None, None)],
)
def test_parse_callback(data, expected):
    assert parse_callback(data) == expected


# ── 인라인 버튼 ─────────────────────────────────


async def test_result_message_has_buttons(logic, services, fake_gemini, messenger):
    _, (log,) = await record(logic, services, fake_gemini)
    markup = messenger.edited[-1]["reply_markup"]
    assert buttons(markup) == [[("📂 카테고리 변경", f"c:{log.id}"), ("🗑️ 삭제", f"d:{log.id}")]]
    assert all(len(data.encode()) <= 64 for row in buttons(markup) for _, data in row)


async def test_multi_entry_buttons_are_numbered(logic, services, fake_gemini, messenger):
    _, logs = await record(logic, services, fake_gemini, entry(), entry(category="운동/신체", ai_summary="러닝"))
    rows = buttons(messenger.edited[-1]["reply_markup"])
    assert rows == [
        [("📂 1 카테고리 변경", f"c:{logs[0].id}"), ("🗑️ 1 삭제", f"d:{logs[0].id}")],
        [("📂 2 카테고리 변경", f"c:{logs[1].id}"), ("🗑️ 2 삭제", f"d:{logs[1].id}")],
    ]


async def test_change_category_one_touch(logic, services, fake_gemini, messenger):
    msg_id, (log,) = await record(logic, services, fake_gemini)

    # 1) [📂 카테고리 변경] → 7개 대분류 펼침
    assert await logic.on_callback(CHAT, msg_id, f"c:{log.id}") is None
    rows = buttons(messenger.edited[-1]["reply_markup"])
    labels = [text for row in rows for text, _ in row]
    assert labels[0] == "✔ 🍚 식사"  # 현재 카테고리 표시
    assert len(labels) == 8 and labels[-1] == "↩️ 취소"

    # 2) [💪 운동/신체] 한 번 탭 (버튼에는 카테고리 id 가 들어 있다)
    target = services.categories.get("운동/신체")
    assert (f"💪 운동/신체", f"s:{log.id}:{target.id}") in [b for row in rows for b in row]
    notice = await logic.on_callback(CHAT, msg_id, f"s:{log.id}:{target.id}")
    assert notice == "📂 '운동/신체'(으)로 바꿨어요"
    assert (await services.repo.get_life_log(log.id)).category == "운동/신체"
    last = messenger.edited[-1]
    assert last["text"].startswith("✅ [운동/신체]")
    assert buttons(last["reply_markup"])[0][0][1] == f"c:{log.id}"  # 원래 버튼으로 복귀


async def test_cancel_category_picker(logic, services, fake_gemini, messenger):
    msg_id, (log,) = await record(logic, services, fake_gemini)
    await logic.on_callback(CHAT, msg_id, f"c:{log.id}")
    await logic.on_callback(CHAT, msg_id, f"b:{log.id}")
    assert buttons(messenger.edited[-1]["reply_markup"]) == [
        [("📂 카테고리 변경", f"c:{log.id}"), ("🗑️ 삭제", f"d:{log.id}")]
    ]
    assert (await services.repo.get_life_log(log.id)).category == "식사"


async def test_delete_and_undo(logic, services, fake_gemini, messenger):
    msg_id, (log,) = await record(logic, services, fake_gemini)
    assert await logic.on_callback(CHAT, msg_id, f"d:{log.id}") == "🗑️ 삭제 완료"
    last = messenger.edited[-1]
    assert last["text"].startswith("🗑️ 삭제 완료")
    assert buttons(last["reply_markup"]) == [[("↩️ 되돌리기", f"u:{log.id}")]]
    assert await services.repo.get_life_log(log.id) is None
    assert (await services.repo.get_life_log(log.id, include_deleted=True)).is_deleted  # Soft Delete

    assert await logic.on_callback(CHAT, msg_id, f"u:{log.id}") == "↩️ 되돌렸어요"
    assert (await services.repo.get_life_log(log.id)) is not None
    assert messenger.edited[-1]["text"].startswith("✅")


async def test_delete_one_of_many(logic, services, fake_gemini, messenger):
    msg_id, logs = await record(logic, services, fake_gemini, entry(), entry(category="운동/신체", ai_summary="러닝"))
    await logic.on_callback(CHAT, msg_id, f"d:{logs[1].id}")
    last = messenger.edited[-1]
    assert "2. 🗑️ 삭제됨 · [운동/신체]" in last["text"]
    rows = buttons(last["reply_markup"])
    assert rows[0][0][1] == f"c:{logs[0].id}"
    assert rows[1] == [("↩️ 2 되돌리기", f"u:{logs[1].id}")]


async def test_deleted_log_cannot_change_category(logic, services, fake_gemini):
    msg_id, (log,) = await record(logic, services, fake_gemini)
    await logic.on_callback(CHAT, msg_id, f"d:{log.id}")
    assert await logic.on_callback(CHAT, msg_id, f"c:{log.id}") == "삭제된 기록이에요."
    assert await logic.on_callback(CHAT, msg_id, f"s:{log.id}:2") == "삭제된 기록은 바꿀 수 없어요."
    assert await logic.on_callback(CHAT, msg_id, f"s:{log.id}:999") == "지금은 쓰지 않는 카테고리예요."


async def test_callback_for_other_message_is_rejected(logic, services, fake_gemini):
    msg_id, (log,) = await record(logic, services, fake_gemini)
    assert await logic.on_callback(CHAT, msg_id + 999, f"d:{log.id}") == "이 기록을 찾을 수 없어요."
    assert await logic.on_callback(CHAT, msg_id, "d:999999") == "이 기록을 찾을 수 없어요."
    assert await logic.on_callback(CHAT, msg_id, "엉터리") == "알 수 없는 버튼이에요."
    assert await services.repo.get_life_log(log.id) is not None


# ── 답장 수정 ───────────────────────────────────


async def test_reply_edit_changes_only_target(logic, services, fake_gemini, messenger):
    msg_id, (log,) = await record(logic, services, fake_gemini)
    fake_gemini.models.responses.append({
        "edits": [{"index": 1, "entry": entry(event_time="2026-12-10T08:00:00+09:00",
                                              ai_summary="아침으로 칼국수 식사", sub_tags=["아침", "칼국수"])}],
        "reply": "아침 식사로 바꿨어요",
    })
    raw_count = len(await services.repo.all_raw_inputs())

    await logic.on_text(CHAT, 50, "점심 아니고 아침이야", reply_to_bot_message_id=msg_id)

    updated = await services.repo.get_life_log(log.id)
    assert updated.event_time == "2026-12-10T08:00:00+09:00"
    assert updated.ai_summary == "아침으로 칼국수 식사"
    assert updated.category == "식사"
    assert len(await services.repo.all_raw_inputs()) == raw_count  # 새 기록이 생기지 않음

    status = messenger.sent[-1]
    assert status["reply_to"] == 50
    status_text = next(e["text"] for e in messenger.edited if e["message_id"] == status["message_id"])
    assert status_text.startswith("✏️ 아침 식사로 바꿨어요\n→ [식사] 08:00 | 아침으로 칼국수 식사")
    # 원래 확인 메시지도 최신 내용으로 다시 그려짐
    original = [e for e in messenger.edited if e["message_id"] == msg_id][-1]
    assert "08:00 | 아침으로 칼국수 식사" in original["text"]

    # 수정 지시와 현재 기록이 AI 에 함께 전달됨
    prompt = fake_gemini.calls[-1]["contents"][0]
    assert "점심 아니고 아침이야" in prompt and "점심으로 칼국수 식사" in prompt


async def test_reply_edit_amount_and_people(logic, services, fake_gemini):
    msg_id, (log,) = await record(logic, services, fake_gemini)
    fake_gemini.models.responses.append({
        "edits": [{"index": 1, "entry": entry(amount=12000, people=["아내"])}], "reply": "추가했어요"})
    await logic.on_text(CHAT, 51, "금액 12,000원, 아내랑 먹었어", reply_to_bot_message_id=msg_id)
    updated = await services.repo.get_life_log(log.id)
    assert updated.amount == 12000 and updated.people == ["아내"]


async def test_reply_edit_no_change(logic, services, fake_gemini, messenger):
    msg_id, (log,) = await record(logic, services, fake_gemini)
    fake_gemini.models.responses.append({"edits": [], "reply": "무엇을 고칠지 모르겠어요"})
    await logic.on_text(CHAT, 52, "음", reply_to_bot_message_id=msg_id)
    assert messenger.edited[-1]["text"] == "🤔 무엇을 고칠지 모르겠어요"


async def test_reply_edit_ai_failure(logic, services, fake_gemini, messenger):
    msg_id, (log,) = await record(logic, services, fake_gemini)
    fake_gemini.models.responses.append(ConnectionError("down"))
    await logic.on_text(CHAT, 53, "아침이야", reply_to_bot_message_id=msg_id)
    assert messenger.edited[-1]["text"].startswith("⚠️ 고치지 못했어요")
    assert (await services.repo.get_life_log(log.id)).ai_summary == "점심으로 칼국수 식사"


async def test_reply_to_bot_message_without_logs_never_creates_record(logic, services, messenger):
    await logic.on_text(CHAT, 60, "이건 새 기록일까?", reply_to_bot_message_id=12345)
    assert "고칠 기록이 없어요" in messenger.sent[-1]["text"]
    assert await services.repo.all_raw_inputs() == []


async def test_button_text_as_reply_still_works(logic, services, messenger):
    await logic.on_text(CHAT, 61, BTN_TODAY, reply_to_bot_message_id=12345)
    assert "오늘" in messenger.sent[-1]["text"]


# ── /search ─────────────────────────────────────


async def test_search(logic, services, fake_gemini, messenger):
    await record(logic, services, fake_gemini, entry(location="망원동"), message_id=1)
    await record(logic, services, fake_gemini, entry(ai_summary="저녁 삼겹살", sub_tags=["삼겹살"]), message_id=2)
    await logic.search(CHAT, "망원")
    text = messenger.sent[-1]["text"]
    assert text.startswith("🔍 '망원' 최근 1건") and "점심으로 칼국수 식사" in text
    await logic.search(CHAT, "없는말")
    assert messenger.sent[-1]["text"] == "🔍 '없는말' 기록이 없어요."
    await logic.search(CHAT, "  ")
    assert messenger.sent[-1]["text"].startswith("사용법: /search")


# ── /retry ──────────────────────────────────────


async def test_retry(logic, services, fake_gemini, messenger):
    fake_gemini.models.responses.append(ConnectionError("down"))
    await logic.on_text(CHAT, 70, "칼국수")
    await services.ingestion.wait_idle()
    assert messenger.edited[-1]["text"].startswith("⚠️")

    fake_gemini.models.responses.append(ok())
    await logic.retry(CHAT)
    assert messenger.sent[-1]["text"].startswith("🔄 실패했던 기록 1건")
    await services.ingestion.wait_idle()
    result = messenger.sent[-1]
    assert result["text"].startswith("✅") and result["reply_to"] == 70
    assert await services.repo.get_life_logs_by_bot_message(result["message_id"])

    await logic.retry(CHAT)
    assert messenger.sent[-1]["text"] == "✨ 다시 분류할 실패 기록이 없어요."


async def test_retry_reports_api_inputs_to_current_chat(logic, services, fake_gemini, messenger):
    raw = await services.ingestion.create_input(source="widget", input_type="text", text="위젯 기록")
    await services.repo.mark_raw_failed(raw.id, "x")
    fake_gemini.models.responses.append(ok())
    await logic.retry(CHAT)
    await services.ingestion.wait_idle()
    assert messenger.sent[-1]["chat_id"] == CHAT and messenger.sent[-1]["text"].startswith("✅")


# ── /export ─────────────────────────────────────


async def test_export(logic, services, fake_gemini, messenger):
    await logic.export(CHAT)
    assert messenger.sent[-1]["text"] == "아직 내보낼 기록이 없어요."

    await record(logic, services, fake_gemini)
    await logic.export(CHAT)
    md, js = messenger.documents
    assert md["filename"].endswith(".md") and "점심으로 칼국수 식사" in md["data"].decode()
    data = json.loads(js["data"])
    assert data["life_logs_count"] == 1 and data["raw_inputs"][0]["raw_text"] == "칼국수 먹었다"
