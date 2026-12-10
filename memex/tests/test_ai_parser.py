"""AI JSON 파싱 핵심 테스트 (CLAUDE.md 필수 항목)."""

import json

import pytest

from app.db.models import LifeLog
from app.services.ai_parser import (
    AIResponseError,
    extract_json,
    normalize_amount,
    normalize_category,
    normalize_mood_score,
    normalize_tags,
    parse_analysis,
    parse_daily_summary,
    parse_edit,
)
from app.timeutil import get_tz

KST = get_tz("Asia/Seoul")
REC = "2026-12-10T22:10:00+09:00"


def analysis(**kw):
    return parse_analysis(kw.pop("text"), tz=KST, fallback_time=REC, **kw)


# ── JSON 추출 ────────────────────────────────────


@pytest.mark.parametrize(
    "text",
    [
        '{"a": 1}',
        '```json\n{"a": 1}\n```',
        "```\n{\"a\": 1}\n```",
        '여기 결과입니다:\n{"a": 1}\n감사합니다',
    ],
)
def test_extract_json_variants(text):
    assert extract_json(text) == {"a": 1}


@pytest.mark.parametrize("text", [None, "", "   ", "그냥 문장", "{깨진 json"])
def test_extract_json_invalid(text):
    with pytest.raises(AIResponseError):
        extract_json(text)


# ── 필드 정리 ────────────────────────────────────


@pytest.mark.parametrize(
    "value, expected",
    [
        ("식사", "식사"),
        (" 운동 / 신체 ", "운동/신체"),
        ("운동", "운동/신체"),
        ("업무", "일정/업무"),
        ("음식", "식사"),
        ("쇼핑", "소비/장소"),
        ("감정/기분", "감정/생각"),
        ("우주여행", "기타/메모"),
        (None, "기타/메모"),
        (3, "기타/메모"),
    ],
)
def test_normalize_category(value, expected):
    assert normalize_category(value) == expected


def test_normalize_tags():
    tags = normalize_tags(["#점심", "칼국수", "칼국수", " 면 류 ", "", None, "한식", "a", "b", "c", "d"])
    assert tags == ["점심", "칼국수", "면류", "한식", "a", "b"]  # # 제거, 중복 제거, 띄어쓰기 제거, 최대 6개
    assert normalize_tags("점심, 칼국수") == ["점심", "칼국수"]
    assert normalize_tags(None) == []


@pytest.mark.parametrize(
    "value, expected",
    [(3, 3), ("4", 4), (5.0, 5), (0, None), (6, None), (2.5, None), ("좋음", None), (None, None), (True, None)],
)
def test_normalize_mood_score(value, expected):
    assert normalize_mood_score(value) == expected


@pytest.mark.parametrize(
    "value, expected",
    [
        (12000, 12000),
        ("12,000원", 12000),
        ("₩8,500", 8500),
        ("1.2만원", 12000),
        ("3만 5천원", 35000),
        ("5천원", 5000),
        ("12000.0", 12000),
        (-500, None),
        ("없음", None),
        (None, None),
        (True, None),
    ],
)
def test_normalize_amount(value, expected):
    assert normalize_amount(value) == expected


# ── 분류 응답 ────────────────────────────────────


def test_parse_single_entry_simple_fact():
    text = json.dumps(
        {
            "raw_transcript": None,
            "entries": [
                {
                    "event_time": "2026-12-10T12:15:00+09:00",
                    "category": "식사",
                    "ai_summary": "점심으로 칼국수 식사",
                    "sub_tags": ["점심", "칼국수", "면류", "한식"],
                    "mood_score": None,
                    "mood_label": None,
                    "location": None,
                    "people": [],
                    "items": ["칼국수"],
                    "amount": None,
                }
            ],
        },
        ensure_ascii=False,
    )
    result = analysis(text=text, fallback_text="칼국수 먹었다")
    assert result.raw_transcript is None
    (e,) = result.entries
    assert e.category == "식사"
    assert e.event_time == "2026-12-10T12:15:00+09:00"
    assert e.mood_score is None and e.mood_label is None
    assert e.items == ["칼국수"]


def test_parse_multiple_entries_split():
    """복수 사건 분리 (CLAUDE.md 필수 항목): 3개 사건 → 3건, 각자 카테고리·시각 유지."""
    text = json.dumps(
        {
            "raw_transcript": "점심에 제육 먹고 오후 회의에서 스트레스받아서 저녁에 5km 뛰었다",
            "entries": [
                {"event_time": "2026-12-10T12:30:00+09:00", "category": "식사", "ai_summary": "점심 제육볶음",
                 "sub_tags": ["점심", "제육볶음", "한식"], "items": ["제육볶음"]},
                {"event_time": "2026-12-10T15:00:00+09:00", "category": "일정/업무", "ai_summary": "오후 회의 스트레스",
                 "sub_tags": ["회의", "업무", "스트레스"], "mood_score": 2, "mood_label": "스트레스"},
                {"event_time": "2026-12-10T19:00:00+09:00", "category": "운동/신체", "ai_summary": "저녁 5km 러닝",
                 "sub_tags": ["러닝", "유산소", "운동"], "items": ["러닝 5km"]},
            ],
        },
        ensure_ascii=False,
    )
    result = analysis(text=text)
    assert result.raw_transcript.startswith("점심에 제육")
    assert [e.category for e in result.entries] == ["식사", "일정/업무", "운동/신체"]
    assert [e.event_time[11:16] for e in result.entries] == ["12:30", "15:00", "19:00"]
    assert [e.mood_score for e in result.entries] == [None, 2, None]


def test_parse_repairs_sloppy_entry():
    text = json.dumps(
        {
            "entries": [
                {
                    "event_time": "어제 저녁",  # 해석 불가 → 기준 시각
                    "category": "운동",  # 축약 → 운동/신체
                    "ai_summary": "  ",  # 빈 요약 → 원문으로 대체
                    "sub_tags": "#러닝, #유산소",
                    "mood_score": 9,  # 범위 밖 → null
                    "mood_label": "null",
                    "location": "",
                    "people": "아내",
                    "amount": "12,000원",
                }
            ]
        },
        ensure_ascii=False,
    )
    (e,) = analysis(text=text, fallback_text="저녁에 아내랑 러닝").entries
    assert e.event_time == REC
    assert e.category == "운동/신체"
    assert e.ai_summary == "저녁에 아내랑 러닝"
    assert e.sub_tags == ["러닝", "유산소"]
    assert e.mood_score is None and e.mood_label is None
    assert e.location is None
    assert e.people == ["아내"]
    assert e.amount == 12000


def test_parse_utc_time_converted_to_kst():
    text = '{"entries": [{"event_time": "2026-12-10T03:15:00Z", "category": "식사", "ai_summary": "x"}]}'
    assert analysis(text=text).entries[0].event_time == "2026-12-10T12:15:00+09:00"


def test_parse_entries_list_only():
    text = '[{"event_time": "2026-12-10T08:00:00+09:00", "category": "식사", "ai_summary": "아침"}]'
    assert analysis(text=text).entries[0].ai_summary == "아침"


def test_parse_empty_entries_keeps_raw_as_memo():
    """AI 가 사건을 못 찾아도 원문이 있으면 메모로라도 남긴다 (기록 유실 방지)."""
    result = analysis(text='{"raw_transcript": null, "entries": []}', fallback_text="뭔가 적어둠")
    (e,) = result.entries
    assert e.category == "기타/메모"
    assert e.ai_summary == "뭔가 적어둠"
    assert e.event_time == REC


def test_parse_empty_entries_uses_transcript():
    result = analysis(text='{"raw_transcript": "음성으로 남긴 말", "entries": []}')
    assert result.entries[0].ai_summary == "음성으로 남긴 말"


def test_parse_empty_entries_without_any_text_fails():
    with pytest.raises(AIResponseError):
        analysis(text='{"entries": []}')
    with pytest.raises(AIResponseError):
        analysis(text='"문자열"')


def test_parse_long_fallback_summary_truncated():
    result = analysis(text='{"entries": []}', fallback_text="가" * 150)
    assert result.entries[0].ai_summary == "가" * 100 + "…"


# ── 답장 수정 응답 ───────────────────────────────


def make_log(id_, **kw) -> LifeLog:
    base = dict(
        id=id_, raw_input_id=1, source="telegram", recorded_at=REC,
        event_time="2026-12-10T12:15:00+09:00", category="식사", ai_summary="점심으로 칼국수 식사",
        sub_tags=["점심", "칼국수", "면류", "한식"], items=["칼국수"],
        created_at=REC, updated_at=REC,
    )
    base.update(kw)
    return LifeLog(**base)


def entry_dict(log: LifeLog, **changes) -> dict:
    d = {k: getattr(log, k) for k in
         ("event_time", "category", "ai_summary", "sub_tags", "mood_score", "mood_label",
          "location", "people", "items", "amount")}
    d.update(changes)
    return d


def test_parse_edit_returns_only_changed_fields():
    log = make_log(10)
    text = json.dumps(
        {
            "edits": [
                {"index": 1, "entry": entry_dict(
                    log,
                    event_time="2026-12-10T08:00:00+09:00",
                    ai_summary="아침으로 칼국수 식사",
                    sub_tags=["아침", "칼국수", "면류", "한식"],
                )}
            ],
            "reply": "아침 식사로 바꿨어요",
        },
        ensure_ascii=False,
    )
    result = parse_edit(text, current=[log], tz=KST)
    assert result.reply == "아침 식사로 바꿨어요"
    assert result.changes == {
        10: {
            "event_time": "2026-12-10T08:00:00+09:00",
            "ai_summary": "아침으로 칼국수 식사",
            "sub_tags": ["아침", "칼국수", "면류", "한식"],
        }
    }


def test_parse_edit_targets_second_of_multiple():
    logs = [make_log(1), make_log(2, category="운동/신체", ai_summary="러닝", sub_tags=["러닝"], items=[])]
    text = json.dumps(
        {"edits": [{"index": 2, "entry": entry_dict(logs[1], people=["아내"])}], "reply": "추가했어요"},
        ensure_ascii=False,
    )
    assert parse_edit(text, current=logs, tz=KST).changes == {2: {"people": ["아내"]}}


def test_parse_edit_ignores_invalid_targets_and_noops():
    log = make_log(1)
    text = json.dumps(
        {
            "edits": [
                {"index": 0, "entry": entry_dict(log, amount=1)},
                {"index": 5, "entry": entry_dict(log, amount=1)},
                {"index": "x", "entry": entry_dict(log, amount=1)},
                {"index": 1, "entry": entry_dict(log)},  # 아무것도 안 바뀜
            ],
            "reply": "",
        }
    )
    result = parse_edit(text, current=[log], tz=KST)
    assert result.changes == {}
    assert result.reply == "수정했어요."


def test_parse_edit_amount_from_text():
    log = make_log(1)
    text = json.dumps({"edits": [{"index": 1, "entry": entry_dict(log, amount="12,000원")}], "reply": "ok"})
    assert parse_edit(text, current=[log], tz=KST).changes == {1: {"amount": 12000}}


def test_parse_edit_invalid():
    with pytest.raises(AIResponseError):
        parse_edit('{"edits": "x"}', current=[make_log(1)], tz=KST)
    with pytest.raises(AIResponseError):
        parse_edit("[]", current=[make_log(1)], tz=KST)


# ── 하루 회고 ────────────────────────────────────


def test_parse_daily_summary():
    long_line = "가" * 150
    text = json.dumps({"lines": ["첫째 줄", "", long_line, "셋째 줄", "넷째 줄"]}, ensure_ascii=False)
    assert parse_daily_summary(text) == ["첫째 줄", long_line, "셋째 줄"]
    assert parse_daily_summary('{"lines": "한 줄\\n두 줄"}') == ["한 줄", "두 줄"]
    with pytest.raises(AIResponseError):
        parse_daily_summary('{"lines": []}')
