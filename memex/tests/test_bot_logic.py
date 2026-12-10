"""텔레그램 봇 동작 (텔레그램 서버 없이 가짜 Messenger 로)."""

import asyncio

import pytest

from app.bot.keyboards import BTN_RECENT, BTN_TODAY
from app.bot.logic import RECEIVED_TEXT, BotLogic
from tests.fakes import FakeMessenger
from tests.images import jpeg_with_exif

CHAT = 42


def entry(**kw):
    base = {"event_time": "2026-12-10T12:15:00+09:00", "category": "식사", "ai_summary": "점심으로 칼국수 식사",
            "sub_tags": ["점심", "칼국수", "면류", "한식"], "people": [], "items": [], "mood_score": None}
    base.update(kw)
    return base


def ok(*entries, transcript=None):
    return {"raw_transcript": transcript, "entries": list(entries) or [entry()]}


@pytest.fixture
def messenger():
    return FakeMessenger()


@pytest.fixture
def logic(services, messenger):
    return BotLogic(services, messenger, album_delay=0.05)


async def test_start_shows_keyboard_with_routines(logic, messenger):
    await logic.on_start(CHAT)
    (msg,) = messenger.sent
    rows = [[b.text for b in row] for row in msg["reply_markup"].keyboard]
    assert rows[0] == [BTN_TODAY, BTN_RECENT]
    assert rows[1] == ["☕ 모닝커피", "🚶 산책"]


async def test_text_flow_ack_then_result(logic, messenger, services, fake_gemini):
    fake_gemini.models.responses.append(ok())
    await logic.on_text(CHAT, 7, "칼국수 먹었다")

    # 1) 저장 직후 접수 답장 (원본 메시지에 답장)
    ack = messenger.sent[0]
    assert ack["text"] == RECEIVED_TEXT and ack["reply_to"] == 7
    raw = (await services.repo.list_raw_inputs("pending"))[0]
    assert raw.raw_text == "칼국수 먹었다" and raw.telegram_message_id == 7

    # 2) 분류가 끝나면 같은 메시지를 결과로 수정
    await services.ingestion.wait_idle()
    (edit,) = messenger.edited
    assert edit["message_id"] == ack["message_id"]
    assert edit["text"] == "✅ [식사] 12:15 | 점심으로 칼국수 식사 (#점심 #칼국수 #면류 #한식)"

    # 3) 확인 메시지 ↔ 기록 연결 (답장 수정·버튼용)
    (log,) = await services.repo.get_life_logs_by_bot_message(ack["message_id"])
    assert log.ai_summary == "점심으로 칼국수 식사"


async def test_multiple_entries_numbered(logic, messenger, services, fake_gemini):
    fake_gemini.models.responses.append(ok(entry(), entry(category="운동/신체", ai_summary="저녁 러닝",
                                                          event_time="2026-12-10T19:00:00+09:00", sub_tags=[])))
    await logic.on_text(CHAT, 1, "점심 칼국수, 저녁 러닝")
    await services.ingestion.wait_idle()
    text = messenger.edited[0]["text"]
    assert text.splitlines()[0] == "✅ 2개의 기록으로 나눠 저장했어요"
    assert "1. [식사] 12:15" in text and "2. [운동/신체] 19:00 | 저녁 러닝" in text
    assert len(await services.repo.get_life_logs_by_bot_message(messenger.sent[0]["message_id"])) == 2


async def test_ai_failure_message(logic, messenger, services, fake_gemini):
    fake_gemini.models.responses.append(ConnectionError("down"))
    await logic.on_text(CHAT, 1, "칼국수")
    await services.ingestion.wait_idle()
    text = messenger.edited[0]["text"]
    assert text.startswith("⚠️ 원본은 안전하게 저장했어요.") and "/retry" in text


async def test_ack_send_failure_still_saves_and_reports(services, fake_gemini):
    messenger = FakeMessenger(fail_send=True)
    logic = BotLogic(services, messenger)
    fake_gemini.models.responses.append(ok())
    await logic.on_text(CHAT, 1, "칼국수")
    await services.ingestion.wait_idle()
    assert (await services.repo.count_life_logs()) == 1  # 텔레그램 전송이 실패해도 기록은 저장


async def test_edit_failure_falls_back_to_new_message(services, fake_gemini):
    messenger = FakeMessenger(fail_edit=True)
    logic = BotLogic(services, messenger)
    fake_gemini.models.responses.append(ok())
    await logic.on_text(CHAT, 1, "칼국수")
    await services.ingestion.wait_idle()
    result_msg = messenger.sent[-1]
    assert result_msg["text"].startswith("✅")
    assert (await services.repo.get_life_logs_by_bot_message(result_msg["message_id"]))


async def test_routine_with_category_is_instant(logic, messenger, services, fake_gemini):
    await logic.on_text(CHAT, 3, "☕ 모닝커피")
    (msg,) = messenger.sent
    assert msg["text"].startswith("✅ [식사]") and "모닝커피 마심" in msg["text"]
    assert fake_gemini.calls == []
    assert len(await services.repo.get_life_logs_by_bot_message(msg["message_id"])) == 1


async def test_routine_without_category_goes_through_ai(logic, messenger, services, fake_gemini):
    fake_gemini.models.responses.append(ok(entry(category="운동/신체", ai_summary="산책")))
    await logic.on_text(CHAT, 3, "🚶 산책")
    await services.ingestion.wait_idle()
    assert messenger.sent[-1]["text"].startswith("✅ [운동/신체]")


async def test_voice(logic, messenger, services, fake_gemini):
    fake_gemini.models.responses.append(ok(transcript="점심에 칼국수"))
    await logic.on_media(CHAT, 9, b"OggS", kind="voice", mime_type="audio/ogg")
    await services.ingestion.wait_idle()
    raw = (await services.repo.all_raw_inputs())[0]
    assert raw.input_type == "voice" and raw.media_paths[0].endswith(".ogg")
    assert raw.raw_text == "점심에 칼국수"
    assert fake_gemini.calls[0]["contents"][1].inline_data.mime_type == "audio/ogg"


async def test_image_file_keeps_exif(logic, messenger, services, fake_gemini):
    """'파일로 보내기' 사진: 원본 그대로 저장 → 촬영 시각으로 기록."""
    fake_gemini.models.responses.append(ok(entry(event_time=None)))
    photo = jpeg_with_exif(taken="2026:12:07 12:15:00")
    await logic.on_media(CHAT, 9, photo, kind="photo", mime_type="image/jpeg", filename="IMG_1.JPG", caption="칼국수")
    await services.ingestion.wait_idle()
    (log,) = await services.repo.all_life_logs()
    assert log.event_time == "2026-12-07T12:15:00+09:00"
    assert services.media.read_bytes(log.media_paths[0]) == photo
    assert "12/07(월) 12:15" in messenger.edited[0]["text"]  # 보낸 날과 다르면 날짜 표시


async def test_album_flow(logic, messenger, services, fake_gemini):
    fake_gemini.models.responses.append(ok())
    for i in range(3):
        logic.media_begin(chat_id=CHAT, message_id=20 + i, media_group_id="alb")
        await logic.on_media(CHAT, 20 + i, jpeg_with_exif(), kind="photo", mime_type="image/jpeg",
                             caption="점심" if i == 0 else None, media_group_id="alb")
    assert messenger.sent == []  # 묶는 중에는 답장하지 않음
    await asyncio.sleep(0.15)
    await services.ingestion.wait_idle()

    (ack,) = messenger.sent
    assert ack["reply_to"] == 20  # 앨범 첫 사진에 답장
    assert "사진 3장" in fake_gemini.calls[0]["contents"][0]
    (log,) = await services.repo.all_life_logs()
    assert len(log.media_paths) == 3
    assert messenger.edited[0]["text"].startswith("✅")


async def test_unsupported(logic, messenger):
    await logic.on_unsupported(CHAT, 5)
    assert "글·음성·사진" in messenger.sent[0]["text"]


async def test_today_with_summary(logic, messenger, services, fake_gemini, monkeypatch):
    import app.bot.logic as logic_mod
    from datetime import date

    monkeypatch.setattr(logic_mod, "today", lambda tz: date(2026, 12, 10))
    fake_gemini.models.responses.extend([
        ok(entry(event_time="2026-12-10T19:00:00+09:00", category="운동/신체", ai_summary="러닝")),
        ok(entry()),
        {"lines": ["바쁜 하루", "점심이 즐거움", "내일도 화이팅"]},
    ])
    for t in ("러닝", "칼국수"):
        await services.ingestion.process((await services.ingestion.create_input(
            source="telegram", input_type="text", text=t)).id)
    await logic.on_text(CHAT, 1, BTN_TODAY)
    text = messenger.sent[-1]["text"]
    assert text.startswith("📊 12월 10일 (목) 기록 2건")
    assert text.index("🍚 12:15 점심으로 칼국수 식사") < text.index("💪 19:00 러닝")  # 시간순
    assert "📝 하루 회고\n• 바쁜 하루\n• 점심이 즐거움\n• 내일도 화이팅" in text


async def test_today_empty(logic, messenger):
    await logic.today(CHAT)
    assert "오늘은 아직 기록이 없어요" in messenger.sent[0]["text"]


async def test_today_summary_failure_still_lists_logs(logic, messenger, services, fake_gemini, monkeypatch):
    import app.bot.logic as logic_mod
    from datetime import date

    monkeypatch.setattr(logic_mod, "today", lambda tz: date(2026, 12, 10))
    fake_gemini.models.responses.extend([ok(), ConnectionError("down")])
    await services.ingestion.process((await services.ingestion.create_input(
        source="telegram", input_type="text", text="칼국수")).id)
    await logic.today(CHAT)
    text = messenger.sent[-1]["text"]
    assert "점심으로 칼국수 식사" in text and "회고를 만들지 못했어요" in text


async def test_recent(logic, messenger, services, fake_gemini):
    fake_gemini.models.responses.extend([ok(entry(ai_summary=f"기록{i}")) for i in range(7)])
    for i in range(7):
        await services.ingestion.process((await services.ingestion.create_input(
            source="telegram", input_type="text", text=str(i))).id)
    await logic.on_text(CHAT, 1, BTN_RECENT)
    lines = messenger.sent[-1]["text"].splitlines()
    assert lines[0] == "🔎 최근 기록 5개"
    assert lines[2].startswith("1. 12/10(목) 12:15 [식사] 기록6")
    assert len([l for l in lines if l[:2] in {"1.", "2.", "3.", "4.", "5."}]) == 5


async def test_recent_empty(logic, messenger):
    await logic.recent(CHAT)
    assert messenger.sent[0]["text"] == "아직 저장된 기록이 없어요."


async def test_notify_recovered(logic, messenger, services, fake_gemini):
    fake_gemini.models.responses.append(ok())
    raw = await services.ingestion.create_input(
        source="telegram", input_type="text", text="칼국수", telegram_chat_id=CHAT, telegram_message_id=55)
    await services.ingestion.recover_pending(on_done=logic.notify_recovered)
    await services.ingestion.wait_idle()
    (msg,) = messenger.sent
    assert msg["reply_to"] == 55 and msg["text"].startswith("✅")
    assert raw.id


async def test_long_message_is_clipped(logic, messenger, services, fake_gemini):
    fake_gemini.models.responses.append(ok(*[entry(ai_summary="가" * 250) for _ in range(30)]))
    await logic.on_text(CHAT, 1, "많은 기록")
    await services.ingestion.wait_idle()
    assert len(messenger.edited[0]["text"]) <= 4000
