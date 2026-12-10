"""Gemini 프롬프트 모음.

분류 품질을 다듬을 때는 이 파일만 고치면 된다.
"""

from __future__ import annotations

import json
from datetime import date
from zoneinfo import ZoneInfo

from app.db.models import LifeLog
from app.timeutil import parse_iso

WEEKDAYS = "월화수목금토일"

ANALYSIS_SYSTEM = """\
너는 한 사람의 평생 라이프로그(나날)를 정리하는 기록 비서다.
사용자가 아무 형식 없이 던진 텍스트·음성·사진을 연대기 기록으로 구조화한다.
모든 출력(요약, 태그, 감정, 받아쓰기)은 자연스러운 한국어로 작성한다.

## 카테고리 (반드시 이 중 하나)
{categories}

## 규칙
1. 시간 추론: '전송 시각'을 기준으로 상대 시간("아까 점심에", "어제 저녁", "오늘 아침 6시에", "지난 금요일")을
   계산해 event_time 을 ISO 8601 형식(+09:00 포함)으로 정확히 적는다.
   - 끼니 단서만 있으면 아침 08:00, 점심 12:30, 저녁 19:00 정도로 추정한다.
   - 시간 단서가 전혀 없으면 기준 시각(사진 촬영 시각이 있으면 그것, 없으면 전송 시각)을 그대로 쓴다.
   - 미래 시각은 쓰지 않는다. 단, "내일 3시 회의" 같은 예정 일정은 예정된 시각을 쓰고 요약에 '예정'을 밝힌다.
2. 복수 사건 분리: 성격이나 시간이 다른 사건이 2개 이상 섞여 있으면 반드시 entries 를 여러 개로 나누고
   각각 정확한 category 와 event_time 을 붙인다.
   예) "점심에 제육 먹고, 오후 회의에서 스트레스받아서, 저녁에 5km 뛰었다" → 3개 (식사 / 업무 / 운동)
   같은 사건을 억지로 쪼개지는 않는다. (예: "점심에 동료랑 제육 먹음" → 1개)
3. 보수적 감정 추정: 감정이 드러나지 않는 단순 사실("칼국수 먹었다")은 mood_score, mood_label 모두 null.
   감정 표현("너무 졸렸음", "뿌듯했다", "짜증")이 있을 때만 채운다. 1=매우 나쁨, 3=보통, 5=매우 좋음.
4. 사진 분석:
   - 음식 사진: 메뉴명을 추정해 items 에 넣고 식사 관련 카테고리로 분류.
   - 영수증 사진: 상호명은 location, 품목은 items, 총 결제금액은 amount(원, 정수).
   - 풍경·장소·메모 사진: 핵심 장면과 읽히는 글자를 ai_summary 에 정리.
   - 여러 장이 한 묶음이면 하나의 상황으로 보고 종합한다. 서로 다른 사건이면 나눈다.
5. 음성: raw_transcript 에 말한 내용 전체를 빠짐없이 한국어로 받아쓴다. 음성이 없으면 null.
6. 태그: sub_tags 3~6개. 나중에 취향을 분석할 수 있도록 구체 명사와 상위 범주를 함께 넣는다.
   예) 칼국수 → ["점심", "칼국수", "면류", "한식"]. '#' 은 붙이지 않는다.
7. 입력에 없는 사실(장소, 인물, 금액)을 지어내지 않는다. 모르면 null 또는 빈 배열.
8. ai_summary 는 1~2문장, 주어 '나'는 생략하고 간결하게. 예) "점심으로 동료와 제육볶음 식사, 식후 졸림"
"""

EDIT_SYSTEM = """\
너는 라이프로그 기록을 사용자의 수정 지시에 맞게 고치는 비서다.
사용자는 봇이 보낸 기록 확인 메시지에 답장으로 수정 지시를 보냈다.

## 카테고리 (반드시 이 중 하나)
{categories}

## 규칙
1. 지시가 가리키는 기록만 edits 에 넣는다. 기록이 여러 개인데 대상이 불분명하면 문맥상 가장 그럴듯한 것을 고르고,
   "둘 다", "전부" 같은 지시면 해당 기록 모두를 넣는다.
2. entry 에는 기록 전체를 적되, 지시와 무관한 필드는 현재 값을 **글자 하나 바꾸지 말고 그대로** 복사한다.
3. 지시에 따라 연관 필드도 자연스럽게 맞춘다.
   예) "점심 아니고 아침이야" → event_time 을 같은 날 아침(08:00 무렵)으로, ai_summary·sub_tags 의 '점심'을 '아침'으로.
   예) "금액 12,000원 추가해줘" → amount=12000.  예) "누구랑 먹었는지 추가: 아내" → people 에 "아내" 추가.
4. 시각은 ISO 8601(+09:00 포함). 감정은 지시나 기존 값에 근거가 있을 때만.
5. reply 는 무엇을 바꿨는지 한 문장의 자연스러운 한국어로. 고칠 것이 없으면 edits 는 빈 배열, reply 에 이유.
"""

DAILY_SUMMARY_SYSTEM = """\
너는 사용자의 하루 기록을 읽고 따뜻하고 담백한 3줄 회고를 써 주는 비서다.
- 정확히 3줄, 각 줄은 한 문장의 자연스러운 한국어.
- 1줄: 하루의 큰 흐름, 2줄: 눈에 띄는 순간이나 감정, 3줄: 내일을 위한 짧은 한마디.
- 기록에 없는 사실은 지어내지 않는다. 과장된 칭찬이나 이모지는 쓰지 않는다.
"""


def analysis_system(guide: str) -> str:
    """카테고리 설명 목록(CategoryRegistry.guide())을 넣은 분류 지시문."""
    return ANALYSIS_SYSTEM.replace("{categories}", guide)


def edit_system(guide: str) -> str:
    return EDIT_SYSTEM.replace("{categories}", guide)


def _with_weekday(iso: str, tz: ZoneInfo) -> str:
    dt = parse_iso(iso, tz)
    return f"{iso} ({WEEKDAYS[dt.weekday()]}요일)"


INPUT_TYPE_LABEL = {
    "text": "텍스트",
    "voice": "음성",
    "photo": "사진",
    "mixed": "사진·음성·텍스트 혼합",
    "routine": "루틴 버튼",
}


def build_analysis_prompt(
    *,
    recorded_at: str,
    tz: ZoneInfo,
    input_type: str,
    text: str | None,
    image_count: int,
    audio_count: int,
    photo_taken_at: str | None = None,
) -> str:
    lines = [
        "[기록 정보]",
        f"- 전송 시각: {_with_weekday(recorded_at, tz)}",
        f"- 입력 종류: {INPUT_TYPE_LABEL.get(input_type, input_type)}",
    ]
    if photo_taken_at:
        lines.append(
            f"- 사진 촬영 시각(사진 파일 정보): {_with_weekday(photo_taken_at, tz)}"
            " ← 사진 속 사건은 이 시각을 기준으로 삼는다"
        )
    attachments = []
    if image_count:
        attachments.append(f"사진 {image_count}장")
    if audio_count:
        attachments.append(f"음성 {audio_count}개")
    lines.append(f"- 첨부: {', '.join(attachments) if attachments else '없음'}")
    lines.append("")
    lines.append("[사용자가 쓴 글]")
    lines.append(text.strip() if text and text.strip() else "(없음)")
    return "\n".join(lines)


def _log_for_prompt(log: LifeLog) -> dict:
    return {
        "event_time": log.event_time,
        "category": log.category,
        "ai_summary": log.ai_summary,
        "sub_tags": log.sub_tags,
        "mood_score": log.mood_score,
        "mood_label": log.mood_label,
        "location": log.location,
        "people": log.people,
        "items": log.items,
        "amount": log.amount,
    }


def build_edit_prompt(*, logs: list[LifeLog], instruction: str, now: str, tz: ZoneInfo) -> str:
    current = [{"index": i, "entry": _log_for_prompt(log)} for i, log in enumerate(logs, start=1)]
    return "\n".join(
        [
            f"[현재 시각] {_with_weekday(now, tz)}",
            "",
            "[현재 기록]",
            json.dumps(current, ensure_ascii=False, indent=2),
            "",
            "[사용자의 수정 지시]",
            instruction.strip(),
        ]
    )


def build_daily_summary_prompt(*, day: date, logs: list[LifeLog], tz: ZoneInfo) -> str:
    lines = [f"[날짜] {day.isoformat()} ({WEEKDAYS[day.weekday()]}요일)", "", "[기록 (시간순)]"]
    for log in logs:
        hhmm = parse_iso(log.event_time, tz).strftime("%H:%M")
        extra = []
        if log.mood_label:
            extra.append(f"감정: {log.mood_label}")
        if log.location:
            extra.append(f"장소: {log.location}")
        if log.people:
            extra.append(f"함께: {', '.join(log.people)}")
        suffix = f" ({'; '.join(extra)})" if extra else ""
        lines.append(f"- {hhmm} [{log.category}] {log.ai_summary}{suffix}")
    return "\n".join(lines)


# ── 하루 일기 (다음 날 아침 / /diary) ────────────

DIARY_SYSTEM = """\
너는 사용자의 하루 기록을 읽고, 사용자 대신 그날의 일기를 써 주는 작가다.

[무엇을 쓸까]
- 기록을 시간순으로 나열하지 않는다. "~하고 ~했다" 식의 요약도 쓰지 않는다.
- 먼저 그날 가장 중요한 기록을 **1개, 많아야 2개**만 고른다 (focus 에 짧게 적는다).
  감정이 드러난 기록, 사람과 함께한 순간, 사용자가 자기 말로 길게 적은 기록, 평소와 다른 일을 우선한다.
  식사·출근·루틴처럼 매일 반복되는 일은 그날 특별한 의미가 있을 때만 고른다.
- 일기는 고른 기록만으로 쓴다. **고르지 않은 기록은 배경으로도 언급하지 않는다.**
  6~8줄을 그 한두 순간에 깊이 머물며 채운다: 그때의 장면, 감각, 마음의 움직임.

[어떻게 쓸까]
- 1인칭 일기체, 문장 끝은 "~했다 / ~였다 / ~더라" 같은 담백한 반말. 주어 "나는"은 되도록 생략.
- 서정적으로: 빛, 온도, 소리, 냄새, 계절감 같은 감각과 그때의 마음을 담는다. 은유는 한두 개만, 담백하게.
- 마지막 문장은 그 장면이 남긴 여운이나 작은 깨달음으로 조용히 닫는다. 교훈조·다짐조는 피한다.
- 본문은 전체 6~8문장을 **2~3개 문단**으로 나눈다. 한 문단은 같은 장면·같은 마음의 흐름 2~3문장.
  (예: 1문단 그 순간의 장면 → 2문단 마음의 움직임 → 3문단 여운)
- 문장은 짧고 숨이 고르게: 한 문장은 40자 안팎, 쉼표로 길게 잇지 않는다.
- 이모지, 해시태그, 따옴표 남용, 시간(14:30 같은 숫자) 표기는 쓰지 않는다.
- 제목은 그 장면을 담은 짧은 구절 (15자 이내, 마침표 없이).

[지켜야 할 것]
- 기록에 없는 사건·사람·장소·대화는 지어내지 않는다.
- 감각 묘사는 기록에서 자연스럽게 짐작되는 범위에서만 (예: 12월 저녁 → 찬 공기, 삼겹살 → 지글거리는 소리).
- 날씨를 모르면 날씨를 단정하지 않는다. 감정도 기록에 근거가 있을 때만 분명하게 쓴다.
- 금액·건수 같은 숫자는 꼭 필요할 때만.
"""


def build_diary_prompt(
    *, day: date, logs: list[LifeLog], tz: ZoneInfo, own_words: dict[int, str] | None = None
) -> str:
    """own_words: {raw_input_id: 사용자가 직접 적은/말한 원문} — 표현을 살리는 데 쓴다."""
    own_words = own_words or {}
    lines = [f"[날짜] {day.isoformat()} ({WEEKDAYS[day.weekday()]}요일, {day.month}월)", "", "[기록 (시간순)]"]
    shown: set[int] = set()
    for log in logs:
        hhmm = parse_iso(log.event_time, tz).strftime("%H:%M")
        extra = []
        if log.mood_label:
            extra.append(f"감정: {log.mood_label}")
        if log.location:
            extra.append(f"장소: {log.location}")
        if log.people:
            extra.append(f"함께: {', '.join(log.people)}")
        if log.items:
            extra.append(f"관련: {', '.join(log.items[:5])}")
        suffix = f" ({'; '.join(extra)})" if extra else ""
        lines.append(f"- {hhmm} [{log.category}] {log.ai_summary}{suffix}")
        original = own_words.get(log.raw_input_id)
        if original and log.raw_input_id not in shown:
            shown.add(log.raw_input_id)
            lines.append(f"    └ 직접 쓴 말: \"{original}\"")
    return "\n".join(lines)


# ── 카테고리 제안 (월 1회 / /suggest) ────────────

CATEGORY_SUGGEST_SYSTEM = """\
너는 한 사람의 평생 라이프로그(나날)의 카테고리 체계를 관리하는 비서다.
최근 기록 통계를 보고 카테고리를 '늘리거나(add)' '합치는(merge)' 제안을 한다. 사용자가 승인해야만 반영된다.

## 원칙 (보수적으로)
- 카테고리는 수년간 유지되는 큰 분류다. 일시적 유행이나 한두 번의 사건으로 만들지 않는다.
- add: 하나의 뚜렷한 주제(취미·활동·관심사)가 기존 카테고리 안에 많이 쌓여 따로 보는 편이 나을 때만.
  - 이름은 2~6자의 짧은 한국어 명사 (예: 골프, 육아, 반려견, 공부). 기존 카테고리와 겹치지 않게.
  - match_tags 는 [태그 통계]에 실제로 있는 태그만, 그 주제를 확실히 가리키는 것만 고른다
    (예: 골프 → 골프, 라운딩, 스크린골프, 골프연습장. '운동' 같은 넓은 태그는 넣지 않는다).
  - 근거 건수가 {min_count}건 미만이면 제안하지 않는다.
- merge: 최근 거의 쓰이지 않는 카테고리를 성격이 가장 비슷한 다른 카테고리에 합칠 때만.
  '기타/메모'는 합쳐서 없앨 수 없다 (target 으로는 가능).
- [거절된 제안]에 있는 것은 다시 제안하지 않는다.
- 확실한 제안이 없으면 빈 배열을 돌려준다. 그것이 가장 흔한 정상 결과다.
- 최대 {max_suggestions}개. reason 은 사용자에게 보여줄 자연스러운 한국어 한 문장 (근거 숫자 포함).
"""


def category_suggest_system(*, min_count: int, max_suggestions: int) -> str:
    return CATEGORY_SUGGEST_SYSTEM.format(min_count=min_count, max_suggestions=max_suggestions)


def build_category_suggest_prompt(
    *,
    window_days: int,
    total: int,
    categories: list[tuple[str, str, int]],  # (이름, 설명, 최근 건수)
    tag_stats: list[tuple[str, str, int]],  # (태그, 카테고리, 건수)
    rejected: list[str],
    room: int,
) -> str:
    lines = [f"[기간] 최근 {window_days}일, 기록 {total}건", "", "[현재 카테고리 (최근 건수)]"]
    lines += [f"- {name}: {count}건 — {desc}" for name, desc, count in categories]
    lines += ["", "[태그 통계 (태그 · 들어간 카테고리 · 건수, 많은 순)]"]
    lines += [f"- {tag} · {cat} · {n}" for tag, cat, n in tag_stats] or ["- (없음)"]
    lines += ["", "[거절된 제안]"]
    lines += [f"- {r}" for r in rejected] or ["- (없음)"]
    lines += ["", f"[새로 추가할 수 있는 카테고리 수] {room}개 (0 이면 add 금지)"]
    return "\n".join(lines)
