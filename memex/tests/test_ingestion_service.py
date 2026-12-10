"""공통 수집 파이프라인 (Save-First) 테스트."""

import asyncio
import io
from datetime import date

import pytest
from google.genai import errors as genai_errors
from PIL import Image

from app.config import Routine
from app.services.gemini_service import GeminiService
from app.services.ingestion_service import IngestionService, ProcessResult
from app.services.media_storage import MediaStorage
from tests.conftest import KST
from tests.fakes import FakeGeminiClient
from tests.images import jpeg_with_exif

REC = "2026-12-10T22:10:00+09:00"


def entry(**kw):
    base = {"event_time": "2026-12-10T12:15:00+09:00", "category": "식사", "ai_summary": "점심 칼국수",
            "sub_tags": ["점심", "칼국수"], "people": [], "items": [], "mood_score": None}
    base.update(kw)
    return base


def ok(*entries, transcript=None):
    return {"raw_transcript": transcript, "entries": list(entries) or [entry()]}


@pytest.fixture
def media(tmp_path):
    return MediaStorage(tmp_path / "media")


def make_service(repo, media, *responses, gemini=True, **kw):
    client = FakeGeminiClient(*responses)
    svc = IngestionService(
        repo, media, GeminiService(client, model="m", tz=KST) if gemini else None, KST, **kw
    )
    return svc, client


# ── Save-First ──────────────────────────────────


async def test_ingest_saves_raw_before_ai(repo, media):
    started = asyncio.Event()
    release = asyncio.Event()

    class SlowModels:
        calls = 0

        async def generate_content(self, **kw):
            SlowModels.calls += 1
            started.set()
            await release.wait()
            raise ConnectionError("AI 다운")

    client = FakeGeminiClient()
    client.aio.models = SlowModels()
    svc = IngestionService(repo, media, GeminiService(client, model="m", tz=KST), KST)

    raw = await svc.ingest(source="telegram", input_type="text", text="  칼국수 먹었다  ", recorded_at=REC)
    # AI 가 아직 응답하지 않았어도 원본은 이미 DB에 있다
    await started.wait()
    stored = await repo.get_raw_input(raw.id)
    assert stored.status == "pending"
    assert stored.raw_text == "칼국수 먹었다"

    release.set()
    await svc.wait_idle()
    failed = await repo.get_raw_input(raw.id)
    assert failed.status == "failed"  # AI 가 죽어도
    assert failed.raw_text == "칼국수 먹었다"  # 원본은 그대로
    assert "연결하지 못했어요" in failed.error_message


async def test_ingest_success_calls_on_done(repo, media):
    svc, _ = make_service(repo, media, ok(entry(), entry(category="감정/생각", ai_summary="뿌듯함")))
    results: list[ProcessResult] = []

    async def on_done(result):
        results.append(result)

    raw = await svc.ingest(source="telegram", input_type="text", text="칼국수", recorded_at=REC,
                           telegram_chat_id=1, telegram_message_id=2, on_done=on_done)
    await svc.wait_idle()
    (result,) = results
    assert result.ok and result.raw_input_id == raw.id
    assert [l.category for l in result.logs] == ["식사", "감정/생각"]
    assert (await repo.get_raw_input(raw.id)).status == "processed"


async def test_on_done_errors_do_not_break_processing(repo, media):
    svc, _ = make_service(repo, media, ok())

    async def broken(_):
        raise RuntimeError("텔레그램 전송 실패")

    raw = await svc.ingest(source="web", input_type="text", text="x", on_done=broken)
    await svc.wait_idle()
    assert (await repo.get_raw_input(raw.id)).status == "processed"


async def test_without_gemini_key_keeps_raw_as_failed(repo, media):
    svc, _ = make_service(repo, media, gemini=False)
    raw = await svc.ingest(source="telegram", input_type="text", text="칼국수")
    await svc.wait_idle()
    stored = await repo.get_raw_input(raw.id)
    assert stored.status == "failed"
    assert "GEMINI_API_KEY" in stored.error_message


async def test_unexpected_error_marks_failed(repo, media, monkeypatch):
    svc, _ = make_service(repo, media, ok())

    async def boom(*a, **k):
        raise RuntimeError("예상 못한 버그")

    monkeypatch.setattr(repo, "save_life_logs", boom)
    result = await svc.process((await svc.create_input(source="web", input_type="text", text="x")).id)
    assert not result.ok
    assert "예상 못한 버그" in (await repo.get_raw_input(result.raw_input_id)).error_message


# ── 미디어 ──────────────────────────────────────


async def test_voice_sent_as_ogg_and_transcript_saved(repo, media):
    svc, client = make_service(repo, media, ok(transcript="점심에 칼국수 먹었어"))
    path = svc.save_media(b"OggS-voice", mime_type="audio/ogg")
    assert path.endswith(".ogg")
    raw = await svc.create_input(source="telegram", input_type="voice", media_paths=[path])
    result = await svc.process(raw.id)
    assert result.ok
    part = client.calls[0]["contents"][1]
    assert part.inline_data.mime_type == "audio/ogg"
    assert part.inline_data.data == b"OggS-voice"
    assert result.logs[0].media_paths == [path]
    assert (await repo.get_raw_input(raw.id)).raw_text == "점심에 칼국수 먹었어"


async def test_album_photos_metadata_and_gps_never_sent(repo, media):
    svc, client = make_service(repo, media, ok(entry(event_time=None)))
    p1 = svc.save_media(jpeg_with_exif(taken="2026:12:07 12:20:00"), mime_type="image/jpeg")
    p2 = svc.save_media(jpeg_with_exif(taken="2026:12:07 12:15:00", gps=None), filename="IMG_2.jpg")
    original_p1 = media.read_bytes(p1)

    raw = await svc.create_input(source="telegram", input_type="photo", media_paths=[p1], media_group_id="g")
    await repo.append_raw_media(raw.id, [p2])
    result = await svc.process(raw.id)
    assert result.ok

    # AI 요청: 사진 2장, 가장 이른 촬영 시각 힌트, GPS 는 어디에도 없음
    call = client.calls[0]
    prompt, *parts = call["contents"]
    assert "사진 2장" in prompt
    assert "2026-12-07T12:15:00+09:00" in prompt
    assert "37.55" not in prompt and "126.9" not in prompt
    for part in parts:
        assert part.inline_data.mime_type == "image/jpeg"
        with Image.open(io.BytesIO(part.inline_data.data)) as img:
            assert img.getexif().get_ifd(0x8825) == {}

    # 시각을 못 정한 AI 결과 → 촬영 시각으로 저장
    (log,) = result.logs
    assert log.event_time == "2026-12-07T12:15:00+09:00"
    assert log.media_paths == [p1, p2]
    photos = log.extra_metadata["photos"]
    assert photos[0]["path"] == p1 and "gps" in photos[0]
    assert photos[1] == {"path": p2, "taken_at": "2026-12-07T12:15:00+09:00"}

    raw_after = await repo.get_raw_input(raw.id)
    assert raw_after.extra_metadata["photos"] == photos
    assert media.read_bytes(p1) == original_p1  # 원본 파일은 그대로


async def test_photo_metadata_saved_even_if_ai_fails(repo, media):
    svc, _ = make_service(repo, media, gemini=False)
    p = svc.save_media(jpeg_with_exif(), mime_type="image/jpeg")
    raw = await svc.create_input(source="telegram", input_type="photo", media_paths=[p])
    result = await svc.process(raw.id)
    assert not result.ok
    assert (await repo.get_raw_input(raw.id)).extra_metadata["photos"][0]["taken_at"].startswith("2026-12-07")


async def test_missing_media_file_does_not_crash(repo, media):
    svc, client = make_service(repo, media, ok())
    raw = await svc.create_input(source="telegram", input_type="photo", text="캡션",
                                 media_paths=["media/2026/12/없는파일.jpg"])
    result = await svc.process(raw.id)
    assert result.ok
    assert len(client.calls[0]["contents"]) == 1  # 프롬프트만


# ── 처리 중복 방지 / 재시도 / 복구 ──────────────


async def test_processed_raw_is_not_reprocessed(repo, media):
    svc, client = make_service(repo, media, ok())
    raw = await svc.create_input(source="web", input_type="text", text="x")
    first = await svc.process(raw.id)
    second = await svc.process(raw.id)
    assert [l.id for l in second.logs] == [l.id for l in first.logs]
    assert len(client.calls) == 1


async def test_submit_skips_in_flight(repo, media):
    svc, client = make_service(repo, media, ok())
    raw = await svc.create_input(source="web", input_type="text", text="x")
    assert svc.submit(raw.id) is not None
    assert svc.submit(raw.id) is None  # 같은 원본을 두 번 동시에 돌리지 않음
    await svc.wait_idle()
    assert len(client.calls) == 1


async def test_retry_failed(repo, media):
    err = genai_errors.ServerError(503, {"error": {"message": "overloaded"}})
    svc, client = make_service(repo, media, err, ok())
    raw = await svc.ingest(source="telegram", input_type="text", text="칼국수")
    await svc.wait_idle()
    assert (await repo.get_raw_input(raw.id)).status == "failed"

    ids = await svc.retry_failed()
    assert ids == [raw.id]
    await svc.wait_idle()
    assert (await repo.get_raw_input(raw.id)).status == "processed"
    assert len(await repo.get_life_logs_by_raw_input(raw.id)) == 1
    assert await svc.retry_failed() == []


async def test_recover_pending_on_startup(repo, media):
    # 이전 실행에서 저장만 되고 처리 못한 원본 2건
    a = await repo.create_raw_input(source="telegram", input_type="text", recorded_at=REC, raw_text="a")
    b = await repo.create_raw_input(source="telegram", input_type="text", recorded_at=REC, raw_text="b")
    svc, _ = make_service(repo, media, ok(), ok())
    assert await svc.recover_pending() == [a.id, b.id]
    await svc.wait_idle()
    assert (await repo.get_raw_input(a.id)).status == "processed"
    assert (await repo.get_raw_input(b.id)).status == "processed"


async def test_concurrency_limit(repo, media):
    active = 0
    peak = 0

    class CountingModels:
        async def generate_content(self, **kw):
            nonlocal active, peak
            active += 1
            peak = max(peak, active)
            await asyncio.sleep(0.01)
            active -= 1
            from types import SimpleNamespace
            import json
            return SimpleNamespace(text=json.dumps(ok(), ensure_ascii=False), parsed=None)

    client = FakeGeminiClient()
    client.aio.models = CountingModels()
    svc = IngestionService(repo, media, GeminiService(client, model="m", tz=KST), KST, max_concurrency=2)
    for i in range(6):
        await svc.ingest(source="web", input_type="text", text=str(i))
    await svc.wait_idle()
    assert peak <= 2
    assert await repo.count_life_logs() == 6


async def test_shutdown_leaves_unfinished_as_pending(repo, media):
    class HangingModels:
        async def generate_content(self, **kw):
            await asyncio.sleep(3600)

    client = FakeGeminiClient()
    client.aio.models = HangingModels()
    svc = IngestionService(repo, media, GeminiService(client, model="m", tz=KST), KST)
    raw = await svc.ingest(source="web", input_type="text", text="x")
    await asyncio.sleep(0)
    await svc.shutdown(timeout=0.05)
    assert (await repo.get_raw_input(raw.id)).status == "pending"  # 다음 실행 때 recover_pending 대상


# ── 루틴 ────────────────────────────────────────


async def test_routine_with_category_records_instantly_without_ai(repo, media):
    svc, client = make_service(repo, media)
    routine = Routine(label="☕ 모닝커피", text="모닝커피 마심", category="식사", tags=["커피", "모닝루틴"])
    result = await svc.record_routine(routine, telegram_chat_id=1, telegram_message_id=9)
    assert isinstance(result, ProcessResult) and result.ok
    (log,) = result.logs
    assert log.category == "식사"
    assert log.ai_summary == "모닝커피 마심"
    assert log.sub_tags == ["커피", "모닝루틴"]
    assert log.extra_metadata == {"routine": "☕ 모닝커피"}
    raw = await repo.get_raw_input(log.raw_input_id)
    assert raw.input_type == "routine" and raw.status == "processed"
    assert log.event_time == raw.recorded_at
    assert client.calls == []


async def test_routine_without_category_uses_ai(repo, media):
    svc, client = make_service(repo, media, ok(entry(category="운동/신체", ai_summary="산책")))
    raw = await svc.record_routine(Routine(label="🚶 산책", text="산책함"))
    await svc.wait_idle()
    assert (await repo.get_raw_input(raw.id)).status == "processed"
    assert len(client.calls) == 1


# ── 답장 수정 / 하루 요약 ───────────────────────


async def test_edit_by_instruction_updates_only_changes(repo, media):
    svc, _ = make_service(
        repo, media, ok(),
        {"edits": [{"index": 1, "entry": entry(amount=12000)}], "reply": "금액을 추가했어요"},
    )
    raw = await svc.create_input(source="telegram", input_type="text", text="칼국수")
    (log,) = (await svc.process(raw.id)).logs
    updated, reply = await svc.edit_by_instruction([log], "금액 12,000원 추가해줘")
    assert reply == "금액을 추가했어요"
    (u,) = updated
    assert u.amount == 12000
    assert u.ai_summary == log.ai_summary


async def test_daily_summary(repo, media):
    svc, client = make_service(
        repo, media,
        ok(entry(event_time="2026-12-10T19:00:00+09:00", ai_summary="저녁")),
        ok(entry(event_time="2026-12-10T08:00:00+09:00", ai_summary="아침")),
        ok(entry(event_time="2026-12-11T08:00:00+09:00", ai_summary="다음날")),
        {"lines": ["a", "b", "c"]},
    )
    for t in ("1", "2", "3"):
        await svc.process((await svc.create_input(source="web", input_type="text", text=t)).id)
    logs, lines = await svc.daily_summary(date(2026, 12, 10))
    assert [l.ai_summary for l in logs] == ["아침", "저녁"]  # 그날 것만, 시간순
    assert lines == ["a", "b", "c"]

    empty_logs, empty_lines = await svc.daily_summary(date(2026, 1, 1))
    assert empty_logs == [] and empty_lines == []
    assert len(client.calls) == 4  # 빈 날은 AI 호출 안 함
