"""전체 기록 내보내기 (평생 데이터 백업). 봇 /export 와 API 가 같이 쓴다.

- JSON: 기계가 다시 읽을 수 있는 완전한 백업 (원본 입력 + 구조화 기록)
- Markdown: 사람이 읽는 날짜별 일기 형태
"""

from __future__ import annotations

import json
from collections.abc import Iterable
from itertools import groupby
from zoneinfo import ZoneInfo

from app.db.models import LifeLog, RawInput
from app.formatting import WEEKDAYS, details
from app.timeutil import parse_iso

EXPORT_VERSION = 1


def export_json(
    logs: Iterable[LifeLog], raw_inputs: Iterable[RawInput], *, exported_at: str
) -> bytes:
    logs, raw_inputs = list(logs), list(raw_inputs)
    data = {
        "version": EXPORT_VERSION,
        "exported_at": exported_at,
        "life_logs_count": len(logs),
        "raw_inputs_count": len(raw_inputs),
        "life_logs": [log.model_dump() for log in logs],
        "raw_inputs": [raw.model_dump() for raw in raw_inputs],
    }
    return json.dumps(data, ensure_ascii=False, indent=2).encode("utf-8")


def export_markdown(logs: Iterable[LifeLog], *, tz: ZoneInfo, exported_at: str, title: str = "Memex 기록") -> bytes:
    """날짜별 Markdown. logs 는 시간순(오래된 것 먼저)이어야 한다."""
    logs = list(logs)
    out = [f"# {title}", "", f"> 내보낸 시각: {exported_at} · 기록 {len(logs)}건", ""]
    for day, day_logs in groupby(logs, key=lambda l: parse_iso(l.event_time, tz).date()):
        out.append(f"## {day.isoformat()} ({WEEKDAYS[day.weekday()]})")
        out.append("")
        for log in day_logs:
            time = parse_iso(log.event_time, tz).strftime("%H:%M")
            line = f"- **{time}** `{log.category}` {log.ai_summary}"
            extras = details(log)
            if log.items:
                extras.append("🧾" + ", ".join(log.items))
            if extras:
                line += " · " + " · ".join(extras)
            if log.sub_tags:
                line += "  " + " ".join(f"#{t}" for t in log.sub_tags)
            out.append(line)
            for path in log.media_paths:
                out.append(f"  - 첨부: `{path}`")
        out.append("")
    return "\n".join(out).encode("utf-8")
