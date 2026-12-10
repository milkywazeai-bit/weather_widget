"""복수 사건 분리 → DB 저장까지 이어지는 흐름 (CLAUDE.md 필수 항목)."""

from app.services.gemini_service import AnalysisRequest, GeminiService
from tests.conftest import KST
from tests.fakes import FakeGeminiClient

VOICE_RESULT = {
    "raw_transcript": "어제 저녁에 아내랑 삼겹살 먹었고 오늘 아침엔 6시에 일어나서 스트레칭했어. 요즘 좀 뿌듯하다.",
    "entries": [
        {"event_time": "2026-12-09T19:00:00+09:00", "category": "식사", "ai_summary": "아내와 저녁 삼겹살",
         "sub_tags": ["저녁", "삼겹살", "고기", "한식"], "people": ["아내"], "items": ["삼겹살"],
         "mood_score": None, "mood_label": None, "location": None, "amount": None},
        {"event_time": "2026-12-10T06:00:00+09:00", "category": "운동/신체", "ai_summary": "아침 6시 기상 후 스트레칭",
         "sub_tags": ["기상", "스트레칭", "아침루틴"], "people": [], "items": ["스트레칭"],
         "mood_score": None, "mood_label": None, "location": None, "amount": None},
        {"event_time": "2026-12-10T22:10:00+09:00", "category": "감정/생각", "ai_summary": "요즘 생활에 뿌듯함",
         "sub_tags": ["뿌듯함", "회고"], "people": [], "items": [],
         "mood_score": 4, "mood_label": "뿌듯함", "location": None, "amount": None},
    ],
}


async def test_voice_with_three_events_becomes_three_logs(repo):
    raw = await repo.create_raw_input(
        source="telegram", input_type="voice", recorded_at="2026-12-10T22:10:00+09:00",
        media_paths=["media/2026/12/voice.ogg"],
    )
    svc = GeminiService(FakeGeminiClient(VOICE_RESULT), model="m", tz=KST)
    parsed = await svc.analyze(
        AnalysisRequest(recorded_at=raw.recorded_at, input_type="voice", media=[])
    )
    for e in parsed.entries:
        e.media_paths = raw.media_paths
    logs = await repo.save_life_logs(raw.id, parsed.entries, raw_text=parsed.raw_transcript)

    assert len(logs) == 3
    assert [l.category for l in logs] == ["식사", "운동/신체", "감정/생각"]
    assert logs[0].event_time.startswith("2026-12-09T19:00")  # "어제 저녁"
    assert logs[0].people == ["아내"]
    assert [l.mood_score for l in logs] == [None, None, 4]
    assert all(l.media_paths == ["media/2026/12/voice.ogg"] for l in logs)

    raw_after = await repo.get_raw_input(raw.id)
    assert raw_after.status == "processed"
    assert raw_after.raw_text == VOICE_RESULT["raw_transcript"]  # 음성 받아쓰기가 원본에 반영
