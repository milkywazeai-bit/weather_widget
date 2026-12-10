"""시간 처리 유틸리티.

DB에는 모든 시각을 **설정된 시간대(기본 KST)의 ISO 8601 문자열**로 저장한다.
예: ``2026-12-10T22:10:00+09:00``

모든 값이 같은 오프셋(+09:00)·같은 형식으로 저장되므로, SQLite에서
문자열 비교(``BETWEEN``, ``ORDER BY``)만으로 시간순 정렬·범위 검색이 정확하다.
그래서 DB에 넣기 전 시각은 반드시 이 모듈의 ``to_iso`` / ``normalize_iso`` 를 거친다.
"""

from __future__ import annotations

from datetime import date, datetime, time, timedelta
from functools import lru_cache
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


@lru_cache(maxsize=8)
def get_tz(name: str) -> ZoneInfo:
    """시간대 이름을 ZoneInfo 로 변환. 잘못된 이름이면 ValueError."""
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise ValueError(f"알 수 없는 시간대입니다: {name!r}") from exc


def now(tz: ZoneInfo) -> datetime:
    """현재 시각 (초 단위까지, 시간대 포함)."""
    return datetime.now(tz).replace(microsecond=0)


def to_iso(dt: datetime, tz: ZoneInfo) -> str:
    """datetime → 저장용 ISO 문자열. 시간대 없는(naive) 값은 tz 기준 시각으로 간주."""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=tz)
    return dt.astimezone(tz).replace(microsecond=0).isoformat()


def now_iso(tz: ZoneInfo) -> str:
    return to_iso(now(tz), tz)


def parse_iso(value: str, tz: ZoneInfo) -> datetime:
    """ISO 문자열 → 시간대 포함 datetime (tz 기준으로 변환).

    - ``Z`` 접미사(UTC) 허용
    - 시간대 없는 값은 tz 기준 시각으로 간주
    - 날짜만 있는 값(``2026-12-10``)은 그날 00:00
    잘못된 형식이면 ValueError.
    """
    if not isinstance(value, str) or not value.strip():
        raise ValueError("빈 시각 문자열입니다")
    text = value.strip()
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    dt = datetime.fromisoformat(text)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=tz)
    return dt.astimezone(tz).replace(microsecond=0)


def normalize_iso(value: str | None, tz: ZoneInfo, fallback: str) -> str:
    """외부(AI·API)에서 받은 시각을 저장 형식으로 정규화.

    해석할 수 없으면 ``fallback`` (보통 recorded_at)을 그대로 돌려준다.
    AI가 시각을 이상하게 만들어도 기록 자체는 저장되도록 하기 위함.
    """
    if not value:
        return fallback
    try:
        return to_iso(parse_iso(value, tz), tz)
    except (ValueError, TypeError):
        return fallback


def day_range(day: date, tz: ZoneInfo) -> tuple[str, str]:
    """특정 날짜의 [시작, 다음날 시작) ISO 문자열. ``start <= t < end`` 로 조회."""
    start = datetime.combine(day, time.min, tzinfo=tz)
    end = start + timedelta(days=1)
    return to_iso(start, tz), to_iso(end, tz)


def today(tz: ZoneInfo) -> date:
    return now(tz).date()
