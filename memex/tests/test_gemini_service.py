from datetime import date

import pytest
from google.genai import errors as genai_errors

from app.db.models import LifeLog
from app.constants import BASE_CATEGORY_NAMES
from app.schemas import AIDailySummary, schemas_for
from app.services.gemini_service import AIError, AnalysisRequest, GeminiService, MediaPart, create_client
from app.timeutil import get_tz
from tests.fakes import FakeGeminiClient

KST = get_tz("Asia/Seoul")
REC = "2026-12-10T22:10:00+09:00"  # 목요일

ONE_ENTRY = {
    "raw_transcript": None,
    "entries": [{"event_time": "2026-12-10T12:15:00+09:00", "category": "식사", "ai_summary": "점심 칼국수",
                 "sub_tags": ["점심", "칼국수"], "people": [], "items": [], "mood_score": None}],
}


def service(*responses, **kw) -> tuple[GeminiService, FakeGeminiClient]:
    client = FakeGeminiClient(*responses)
    return GeminiService(client, model="gemini-3.5-flash", tz=KST, **kw), client


def test_create_client_without_network():
    client = create_client("dummy-key")
    assert hasattr(client.aio.models, "generate_content")


async def test_analyze_text_request_shape():
    svc, client = service(ONE_ENTRY)
    result = await svc.analyze(AnalysisRequest(recorded_at=REC, input_type="text", text="칼국수 먹었다"))
    assert result.entries[0].ai_summary == "점심 칼국수"

    (call,) = client.calls
    assert call["model"] == "gemini-3.5-flash"
    config = call["config"]
    assert config.response_mime_type == "application/json"
    assert config.response_schema is schemas_for(BASE_CATEGORY_NAMES).analysis  # Pydantic 스키마 강제
    category = config.response_schema.model_json_schema()["$defs"]["AIEntry"]["properties"]["category"]
    assert category["enum"] == ["식사", "운동/신체", "감정/생각", "일정/업무", "소비/장소", "취미/문화", "기타/메모"]
    assert "식사" in config.system_instruction and "기타/메모" in config.system_instruction
    (prompt,) = call["contents"]
    assert "2026-12-10T22:10:00+09:00 (목요일)" in prompt  # 요일 포함 → "어제", "지난 금요일" 추론
    assert "칼국수 먹었다" in prompt
    assert "촬영 시각" not in prompt


async def test_analyze_sends_audio_as_ogg_without_conversion():
    voice = b"OggS\x00fake-opus"
    svc, client = service({"raw_transcript": "점심에 칼국수", "entries": ONE_ENTRY["entries"]})
    result = await svc.analyze(
        AnalysisRequest(recorded_at=REC, input_type="voice", media=[MediaPart(voice, "audio/ogg")])
    )
    assert result.raw_transcript == "점심에 칼국수"
    prompt, part = client.calls[0]["contents"]
    assert "음성 1개" in prompt
    assert part.inline_data.mime_type == "audio/ogg"
    assert part.inline_data.data == voice  # 바이트 그대로


async def test_analyze_photos_with_taken_at_hint():
    taken = "2026-12-07T12:15:00+09:00"
    svc, client = service({"entries": [{"event_time": "모름", "category": "식사", "ai_summary": "칼국수 사진"}]})
    result = await svc.analyze(
        AnalysisRequest(
            recorded_at=REC,
            input_type="photo",
            media=[MediaPart(b"\xff\xd8a", "image/jpeg"), MediaPart(b"\xff\xd8b", "image/jpeg")],
            photo_taken_at=taken,
        )
    )
    # AI 가 시각을 못 정하면 전송 시각이 아니라 촬영 시각을 쓴다
    assert result.entries[0].event_time == taken
    prompt = client.calls[0]["contents"][0]
    assert "사진 2장" in prompt
    assert "사진 촬영 시각" in prompt and taken in prompt
    assert len(client.calls[0]["contents"]) == 3


async def test_analyze_ignores_unparsable_taken_at():
    svc, client = service({"entries": [{"event_time": None, "category": "식사", "ai_summary": "x"}]})
    result = await svc.analyze(
        AnalysisRequest(recorded_at=REC, input_type="photo", photo_taken_at="0000:00:00 00:00:00")
    )
    assert result.entries[0].event_time == REC
    assert "촬영 시각" not in client.calls[0]["contents"][0]


async def test_analyze_retries_once_on_broken_json():
    svc, client = service("이건 JSON 이 아님", ONE_ENTRY)
    result = await svc.analyze(AnalysisRequest(recorded_at=REC, input_type="text", text="칼국수"))
    assert len(result.entries) == 1
    assert len(client.calls) == 2


async def test_analyze_gives_up_after_attempts():
    svc, client = service("깨짐", "또 깨짐")
    with pytest.raises(AIError, match="이해하지 못했어요"):
        await svc.analyze(AnalysisRequest(recorded_at=REC, input_type="text", text="x"))
    assert len(client.calls) == 2


async def test_analyze_api_error_is_wrapped():
    err = genai_errors.ServerError(503, {"error": {"message": "overloaded"}})
    svc, client = service(err)
    with pytest.raises(AIError, match="503"):
        await svc.analyze(AnalysisRequest(recorded_at=REC, input_type="text", text="x"))
    assert len(client.calls) == 1  # 서버 오류는 SDK 가 이미 재시도함 → 여기선 바로 실패


async def test_analyze_network_error_is_wrapped():
    svc, _ = service(ConnectionError("down"))
    with pytest.raises(AIError, match="연결하지 못했어요"):
        await svc.analyze(AnalysisRequest(recorded_at=REC, input_type="text", text="x"))


def make_log(id_, **kw) -> LifeLog:
    base = dict(
        id=id_, raw_input_id=1, source="telegram", recorded_at=REC,
        event_time="2026-12-10T12:15:00+09:00", category="식사", ai_summary="점심 칼국수",
        sub_tags=["점심", "칼국수"], created_at=REC, updated_at=REC,
    )
    base.update(kw)
    return LifeLog(**base)


async def test_edit_request_and_result():
    log = make_log(7)
    reply = {
        "edits": [{"index": 1, "entry": {**ONE_ENTRY["entries"][0], "ai_summary": "점심 칼국수",
                                         "sub_tags": ["점심", "칼국수"], "amount": 12000}}],
        "reply": "금액 12,000원을 추가했어요",
    }
    svc, client = service(reply)
    result = await svc.edit(logs=[log], instruction="금액 12,000원 추가해줘", now=REC)
    assert result.changes == {7: {"amount": 12000}}
    call = client.calls[0]
    assert call["config"].response_schema is schemas_for(BASE_CATEGORY_NAMES).edit
    prompt = call["contents"][0]
    assert "금액 12,000원 추가해줘" in prompt
    assert '"index": 1' in prompt and "점심 칼국수" in prompt


async def test_edit_requires_logs():
    svc, _ = service()
    with pytest.raises(AIError):
        await svc.edit(logs=[], instruction="x", now=REC)


async def test_daily_summary():
    logs = [make_log(1, mood_label="즐거움", people=["아내"]), make_log(2, event_time="2026-12-10T19:00:00+09:00",
                                                                     category="운동/신체", ai_summary="러닝")]
    svc, client = service({"lines": ["하루 요약", "즐거운 점심", "내일도 화이팅"]})
    lines = await svc.daily_summary(day=date(2026, 12, 10), logs=logs)
    assert lines == ["하루 요약", "즐거운 점심", "내일도 화이팅"]
    call = client.calls[0]
    assert call["config"].response_schema is AIDailySummary
    prompt = call["contents"][0]
    assert "2026-12-10 (목요일)" in prompt
    assert "12:15 [식사] 점심 칼국수 (감정: 즐거움; 함께: 아내)" in prompt
    assert "19:00 [운동/신체] 러닝" in prompt


async def test_daily_summary_no_logs_skips_ai():
    svc, client = service()
    assert await svc.daily_summary(day=date(2026, 12, 10), logs=[]) == []
    assert client.calls == []



@pytest.mark.parametrize("code, message", [
    (402, "선불 크레딧"), (403, "API 키"), (429, "한도"), (404, "모델"), (500, "코드 500"),
])
async def test_api_errors_explained(code, message):
    from google.genai import errors as genai_errors

    from app.services.gemini_service import AIError, AnalysisRequest, GeminiService
    from tests.fakes import FakeGeminiClient
    from app.timeutil import get_tz

    err = genai_errors.APIError(code, {"error": {"code": code, "message": "x", "status": "S"}})
    svc = GeminiService(FakeGeminiClient(err), model="m", tz=get_tz("Asia/Seoul"))
    with pytest.raises(AIError, match=message):
        await svc.analyze(AnalysisRequest(recorded_at="2026-12-10T12:00:00+09:00", input_type="text", text="x"))
