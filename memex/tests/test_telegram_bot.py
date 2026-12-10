"""python-telegram-bot 연결부: 화이트리스트 무응답 차단, 메시지 종류별 연결.

실제 텔레그램 서버 없이 가짜 업데이트를 넣어 확인한다.
"""

import asyncio

import pytest
from telegram import Update, User
from telegram.ext import ExtBot

from app.bot.telegram_bot import TelegramBot, is_allowed
from tests.conftest import ALLOWED_USER
from tests.fakes import FakeMessenger
from tests.images import jpeg_with_exif

STRANGER = 999


def ok():
    return {"raw_transcript": None, "entries": [{"event_time": "2026-12-10T12:15:00+09:00", "category": "식사",
                                                  "ai_summary": "점심 칼국수", "sub_tags": ["점심"]}]}


@pytest.fixture
async def bot(services, monkeypatch):
    async def fake_get_me(self, *a, **k):
        user = User(1, "Memex", True, username="memex_bot")
        object.__setattr__(self, "_bot_user", user)  # 실제 get_me 처럼 봇 정보를 기억
        return user

    monkeypatch.setattr(ExtBot, "get_me", fake_get_me)
    tg = TelegramBot(services)
    tg.logic.messenger = FakeMessenger()
    tg.logic.albums.delay = 0.05
    downloads = {}

    async def fake_download(msg, file_id, file_size):
        return downloads[file_id]

    monkeypatch.setattr(tg, "_download", fake_download)
    tg.downloads = downloads
    await tg.app.initialize()
    yield tg
    await tg.app.shutdown()


_update_id = 0


def make_update(bot, *, user=ALLOWED_USER, chat_type="private", edited=False, **message):
    global _update_id
    _update_id += 1
    msg = {
        "message_id": message.pop("message_id", _update_id),
        "date": 1765335000,
        "chat": {"id": user if chat_type == "private" else -100, "type": chat_type},
        "from": {"id": user, "is_bot": False, "first_name": "나"},
        **message,
    }
    key = "edited_message" if edited else "message"
    if edited:
        msg["edit_date"] = 1765335100
    return Update.de_json({"update_id": _update_id, key: msg}, bot.app.bot)


async def process(bot, update):
    await bot.app.process_update(update)
    await asyncio.sleep(0)


# ── 화이트리스트 ────────────────────────────────


async def test_is_allowed(bot):
    assert is_allowed(make_update(bot, text="x"), ALLOWED_USER)
    assert not is_allowed(make_update(bot, user=STRANGER, text="x"), ALLOWED_USER)
    assert not is_allowed(make_update(bot, chat_type="group", text="x"), ALLOWED_USER)


@pytest.mark.parametrize(
    "kwargs",
    [
        {"user": STRANGER, "text": "칼국수"},
        {"user": STRANGER, "text": "/start", "entities": [{"type": "bot_command", "offset": 0, "length": 6}]},
        {"user": STRANGER, "text": "/today", "entities": [{"type": "bot_command", "offset": 0, "length": 6}]},
        {"user": STRANGER, "sticker": {"file_id": "s", "file_unique_id": "s", "width": 1, "height": 1,
                                       "is_animated": False, "is_video": False, "type": "regular"}},
        {"chat_type": "group", "text": "그룹에서 보낸 글"},
    ],
)
async def test_strangers_and_groups_get_no_response(bot, services, kwargs):
    await process(bot, make_update(bot, **kwargs))
    assert bot.logic.messenger.sent == []  # 무응답
    assert await services.repo.all_raw_inputs() == []  # 저장도 안 함


async def test_edited_message_is_not_recorded_again(bot, services):
    await process(bot, make_update(bot, edited=True, text="수정한 글"))
    assert await services.repo.all_raw_inputs() == []
    assert bot.logic.messenger.sent == []


# ── 메시지 종류 ─────────────────────────────────


async def test_start_command(bot):
    await process(bot, make_update(bot, text="/start", entities=[{"type": "bot_command", "offset": 0, "length": 6}]))
    assert "Memex" in bot.logic.messenger.sent[0]["text"]


async def test_text_message(bot, services, fake_gemini):
    fake_gemini.models.responses.append(ok())
    await process(bot, make_update(bot, text="칼국수 먹었다", message_id=77))
    await services.ingestion.wait_idle()
    (raw,) = await services.repo.all_raw_inputs()
    assert raw.raw_text == "칼국수 먹었다" and raw.telegram_message_id == 77 and raw.telegram_chat_id == ALLOWED_USER
    assert bot.logic.messenger.edited[0]["text"].startswith("✅")


async def test_voice_message(bot, services, fake_gemini):
    fake_gemini.models.responses.append(ok())
    bot.downloads["v1"] = b"OggS-voice"
    await process(bot, make_update(bot, voice={"file_id": "v1", "file_unique_id": "v1", "duration": 3,
                                               "mime_type": "audio/ogg", "file_size": 10}))
    await services.ingestion.wait_idle()
    (raw,) = await services.repo.all_raw_inputs()
    assert raw.input_type == "voice"
    assert services.media.read_bytes(raw.media_paths[0]) == b"OggS-voice"


async def test_photo_uses_largest_size(bot, services, fake_gemini):
    fake_gemini.models.responses.append(ok())
    bot.downloads["big"] = jpeg_with_exif(gps=None, taken=None)
    sizes = [{"file_id": "small", "file_unique_id": "s", "width": 90, "height": 60},
             {"file_id": "big", "file_unique_id": "b", "width": 1280, "height": 960}]
    await process(bot, make_update(bot, photo=sizes, caption="점심"))
    await services.ingestion.wait_idle()
    (raw,) = await services.repo.all_raw_inputs()
    assert raw.input_type == "photo" and raw.raw_text == "점심"
    assert raw.media_paths[0].endswith(".jpg")


async def test_image_sent_as_file(bot, services, fake_gemini):
    fake_gemini.models.responses.append(ok())
    bot.downloads["d1"] = jpeg_with_exif()
    await process(bot, make_update(bot, document={"file_id": "d1", "file_unique_id": "d1", "file_name": "IMG_0001.jpg",
                                                  "mime_type": "image/jpeg", "file_size": 2000}))
    await services.ingestion.wait_idle()
    (raw,) = await services.repo.all_raw_inputs()
    assert raw.input_type == "photo"
    assert raw.extra_metadata["photos"][0]["gps"]  # 원본이라 GPS 보존


async def test_album_via_updates(bot, services, fake_gemini):
    fake_gemini.models.responses.append(ok())
    for i in range(3):
        bot.downloads[f"p{i}"] = jpeg_with_exif()
        await process(bot, make_update(bot, media_group_id="999", photo=[
            {"file_id": f"p{i}", "file_unique_id": f"p{i}", "width": 10, "height": 10}]))
    await asyncio.sleep(0.15)
    await services.ingestion.wait_idle()
    (raw,) = await services.repo.all_raw_inputs()
    assert len(raw.media_paths) == 3 and raw.status == "processed"
    assert len(bot.logic.messenger.sent) == 1  # 접수 답장도 한 번만


async def test_download_failure(bot, services, monkeypatch):
    async def broken(msg, file_id, file_size):
        raise ConnectionError("down")

    monkeypatch.setattr(bot, "_download", broken)
    await process(bot, make_update(bot, voice={"file_id": "x", "file_unique_id": "x", "duration": 1}))
    assert "파일을 받지 못했어요" in bot.logic.messenger.sent[0]["text"]


async def test_unsupported_message(bot, services):
    await process(bot, make_update(bot, location={"latitude": 37.5, "longitude": 127.0}))
    assert "글·음성·사진" in bot.logic.messenger.sent[0]["text"]
    assert await services.repo.all_raw_inputs() == []


# ── 7단계: 버튼·답장·명령어 연결 ────────────────


def command(bot, text, **kw):
    name = text.split()[0]
    return make_update(bot, text=text, entities=[{"type": "bot_command", "offset": 0, "length": len(name)}], **kw)


def callback_update(bot, *, data, message_id, user=ALLOWED_USER):
    global _update_id
    _update_id += 1
    return Update.de_json({
        "update_id": _update_id,
        "callback_query": {
            "id": str(_update_id), "chat_instance": "ci", "data": data,
            "from": {"id": user, "is_bot": False, "first_name": "나"},
            "message": {"message_id": message_id, "date": 1765335000, "chat": {"id": user, "type": "private"},
                        "from": {"id": 1, "is_bot": True, "first_name": "Memex"}, "text": "✅ ..."},
        },
    }, bot.app.bot)


@pytest.fixture
def answers(bot, monkeypatch):
    got = []

    async def fake_answer(self, text=None, *a, **k):
        got.append(text)
        return True

    from telegram import CallbackQuery
    monkeypatch.setattr(CallbackQuery, "answer", fake_answer)
    return got


async def recorded(bot, services, fake_gemini):
    fake_gemini.models.responses.append(ok())
    await process(bot, make_update(bot, text="칼국수"))
    await services.ingestion.wait_idle()
    msg_id = bot.logic.messenger.edited[-1]["message_id"]
    (log,) = await services.repo.get_life_logs_by_bot_message(msg_id)
    return msg_id, log


async def test_callback_delete_via_update(bot, services, fake_gemini, answers):
    msg_id, log = await recorded(bot, services, fake_gemini)
    await process(bot, callback_update(bot, data=f"d:{log.id}", message_id=msg_id))
    assert answers == ["🗑️ 삭제 완료"]
    assert await services.repo.get_life_log(log.id) is None


async def test_callback_from_stranger_is_ignored(bot, services, fake_gemini, answers):
    msg_id, log = await recorded(bot, services, fake_gemini)
    await process(bot, callback_update(bot, data=f"d:{log.id}", message_id=msg_id, user=STRANGER))
    assert answers == []
    assert await services.repo.get_life_log(log.id) is not None


async def test_reply_to_bot_message_edits(bot, services, fake_gemini):
    msg_id, log = await recorded(bot, services, fake_gemini)
    fake_gemini.models.responses.append({"edits": [{"index": 1, "entry": {
        **ok()["entries"][0], "amount": 12000}}], "reply": "금액 추가"})
    reply = {"message_id": msg_id, "date": 1765335000, "chat": {"id": ALLOWED_USER, "type": "private"},
             "from": {"id": 1, "is_bot": True, "first_name": "Memex"}, "text": "✅ ..."}
    await process(bot, make_update(bot, text="12000원 추가", reply_to_message=reply))
    assert (await services.repo.get_life_log(log.id)).amount == 12000
    assert len(await services.repo.all_raw_inputs()) == 1


async def test_reply_to_own_message_is_new_record(bot, services, fake_gemini):
    fake_gemini.models.responses.append(ok())
    mine = {"message_id": 5, "date": 1765335000, "chat": {"id": ALLOWED_USER, "type": "private"},
            "from": {"id": ALLOWED_USER, "is_bot": False, "first_name": "나"}, "text": "예전 글"}
    await process(bot, make_update(bot, text="덧붙임", reply_to_message=mine))
    await services.ingestion.wait_idle()
    assert len(await services.repo.all_raw_inputs()) == 1  # 내 메시지에 대한 답장은 그냥 새 기록


async def test_search_retry_export_commands(bot, services, fake_gemini):
    await recorded(bot, services, fake_gemini)
    messenger = bot.logic.messenger
    await process(bot, command(bot, "/search 칼국수"))
    assert messenger.sent[-1]["text"].startswith("🔍 '칼국수' 최근 1건")
    await process(bot, command(bot, "/retry"))
    assert messenger.sent[-1]["text"] == "✨ 다시 분류할 실패 기록이 없어요."
    await process(bot, command(bot, "/export"))
    md, js = messenger.documents
    assert md["filename"].endswith(".md") and js["filename"].endswith(".json")
