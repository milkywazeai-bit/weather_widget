"""기록을 사람이 읽는 한 줄 문장으로 만든다 (텔레그램 봇·API 응답·내보내기 공용).

예: ``[식사] 12:15 | 점심으로 칼국수 식사 (#점심 #칼국수 #면류 #한식)``
"""

from __future__ import annotations

from zoneinfo import ZoneInfo

from app.db.models import LifeLog
from app.timeutil import parse_iso

WEEKDAYS = "월화수목금토일"

CATEGORY_EMOJI = {
    "식사": "🍚",
    "운동/신체": "💪",
    "감정/생각": "💭",
    "일정/업무": "📅",
    "소비/장소": "🛍️",
    "취미/문화": "🎨",
    "기타/메모": "📝",
}


def hhmm(iso: str, tz: ZoneInfo) -> str:
    return parse_iso(iso, tz).strftime("%H:%M")


def when_label(log: LifeLog, tz: ZoneInfo) -> str:
    """사건 시각 표시. 보낸 날과 다른 날이면 날짜도 붙인다 (예: 12/09(화) 19:00)."""
    event = parse_iso(log.event_time, tz)
    recorded = parse_iso(log.recorded_at, tz)
    if event.date() == recorded.date():
        return event.strftime("%H:%M")
    return f"{event:%m/%d}({WEEKDAYS[event.weekday()]}) {event:%H:%M}"


def format_amount(amount: int) -> str:
    return f"{amount:,}원"


def details(log: LifeLog) -> list[str]:
    """장소·인물·금액·감정 칩."""
    chips = []
    if log.location:
        chips.append(f"📍{log.location}")
    if log.people:
        chips.append(f"👥{', '.join(log.people)}")
    if log.amount is not None:
        chips.append(f"💰{format_amount(log.amount)}")
    if log.mood_label:
        chips.append(f"🙂{log.mood_label}" + (f"({log.mood_score}/5)" if log.mood_score else ""))
    return chips


def format_log_line(log: LifeLog, tz: ZoneInfo) -> str:
    tags = " ".join(f"#{t}" for t in log.sub_tags)
    line = f"[{log.category}] {when_label(log, tz)} | {log.ai_summary}"
    if tags:
        line += f" ({tags})"
    chips = details(log)
    if chips:
        line += " " + " ".join(chips)
    return line


def format_list_line(log: LifeLog, tz: ZoneInfo) -> str:
    """목록용 한 줄 (날짜 항상 표시). 예: ``12/10(목) 12:15 [식사] 점심 칼국수 #점심 #칼국수``"""
    event = parse_iso(log.event_time, tz)
    line = f"{event:%m/%d}({WEEKDAYS[event.weekday()]}) {event:%H:%M} [{log.category}] {log.ai_summary}"
    if log.sub_tags:
        line += " " + " ".join(f"#{t}" for t in log.sub_tags[:4])
    return line


def format_saved_message(logs: list[LifeLog], tz: ZoneInfo) -> str:
    """저장 직후 확인 메시지. 1건이면 한 줄, 여러 건이면 번호를 붙인다. 삭제한 기록은 표시만 남긴다."""
    if not logs:
        return "저장된 기록이 없어요."
    if len(logs) == 1:
        log = logs[0]
        if log.is_deleted:
            return f"🗑️ 삭제 완료\n{format_log_line(log, tz)}"
        return f"✅ {format_log_line(log, tz)}"
    lines = [f"✅ {len(logs)}개의 기록으로 나눠 저장했어요"]
    for i, log in enumerate(logs, start=1):
        mark = "🗑️ 삭제됨 · " if log.is_deleted else ""
        lines.append(f"{i}. {mark}{format_log_line(log, tz)}")
    return "\n".join(lines)
