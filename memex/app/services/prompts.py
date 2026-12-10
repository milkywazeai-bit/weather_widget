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

CATEGORY_GUIDE = """\
1. 식사: 아침·점심·저녁, 간식, 커피, 음주, 음식 사진
2. 운동/신체: 러닝, 헬스, 골프, 스트레칭, 수면 시간, 몸 상태·피로·통증, 영양제
3. 감정/생각: 기분 변화, 고민, 회고, 감사, 문득 떠오른 아이디어·다짐
4. 일정/업무: 회의, 프로젝트, 외근, 집안일, 주요 약속 및 할 일
5. 소비/장소: 쇼핑, 영수증, 카페·맛집·여행지 방문 (식사 자체가 중심이면 '식사' + location 기입)
6. 취미/문화: 독서, 유튜브·영화 감상, 요리, 공부, 관심사 탐구
7. 기타/메모: 위 6가지에 속하지 않는 단순 기록·차량/생활 관리 메모"""

ANALYSIS_SYSTEM = f"""\
너는 한 사람의 평생 라이프로그(Memex)를 정리하는 기록 비서다.
사용자가 아무 형식 없이 던진 텍스트·음성·사진을 연대기 기록으로 구조화한다.
모든 출력(요약, 태그, 감정, 받아쓰기)은 자연스러운 한국어로 작성한다.

## 카테고리 (반드시 이 7개 중 하나)
{CATEGORY_GUIDE}

## 규칙
1. 시간 추론: '전송 시각'을 기준으로 상대 시간("아까 점심에", "어제 저녁", "오늘 아침 6시에", "지난 금요일")을
   계산해 event_time 을 ISO 8601 형식(+09:00 포함)으로 정확히 적는다.
   - 끼니 단서만 있으면 아침 08:00, 점심 12:30, 저녁 19:00 정도로 추정한다.
   - 시간 단서가 전혀 없으면 기준 시각(사진 촬영 시각이 있으면 그것, 없으면 전송 시각)을 그대로 쓴다.
   - 미래 시각은 쓰지 않는다. 단, "내일 3시 회의" 같은 예정 일정은 예정된 시각을 쓰고 요약에 '예정'을 밝힌다.
2. 복수 사건 분리: 성격이나 시간이 다른 사건이 2개 이상 섞여 있으면 반드시 entries 를 여러 개로 나누고
   각각 정확한 category 와 event_time 을 붙인다.
   예) "점심에 제육 먹고, 오후 회의에서 스트레스받아서, 저녁에 5km 뛰었다" → 3개 (식사 / 일정/업무 / 운동/신체)
   같은 사건을 억지로 쪼개지는 않는다. (예: "점심에 동료랑 제육 먹음" → 1개)
3. 보수적 감정 추정: 감정이 드러나지 않는 단순 사실("칼국수 먹었다")은 mood_score, mood_label 모두 null.
   감정 표현("너무 졸렸음", "뿌듯했다", "짜증")이 있을 때만 채운다. 1=매우 나쁨, 3=보통, 5=매우 좋음.
4. 사진 분석:
   - 음식 사진: 메뉴명을 추정해 items 에 넣고 '식사'로 분류.
   - 영수증 사진: 상호명은 location, 품목은 items, 총 결제금액은 amount(원, 정수).
   - 풍경·장소·메모 사진: 핵심 장면과 읽히는 글자를 ai_summary 에 정리.
   - 여러 장이 한 묶음이면 하나의 상황으로 보고 종합한다. 서로 다른 사건이면 나눈다.
5. 음성: raw_transcript 에 말한 내용 전체를 빠짐없이 한국어로 받아쓴다. 음성이 없으면 null.
6. 태그: sub_tags 3~6개. 나중에 취향을 분석할 수 있도록 구체 명사와 상위 범주를 함께 넣는다.
   예) 칼국수 → ["점심", "칼국수", "면류", "한식"]. '#' 은 붙이지 않는다.
7. 입력에 없는 사실(장소, 인물, 금액)을 지어내지 않는다. 모르면 null 또는 빈 배열.
8. ai_summary 는 1~2문장, 주어 '나'는 생략하고 간결하게. 예) "점심으로 동료와 제육볶음 식사, 식후 졸림"
"""

EDIT_SYSTEM = f"""\
너는 라이프로그 기록을 사용자의 수정 지시에 맞게 고치는 비서다.
사용자는 봇이 보낸 기록 확인 메시지에 답장으로 수정 지시를 보냈다.

## 카테고리 (반드시 이 7개 중 하나)
{CATEGORY_GUIDE}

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
