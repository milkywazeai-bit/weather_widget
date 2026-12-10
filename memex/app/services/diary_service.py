"""하루 일기: 그날 기록 중 한 장면을 골라 AI 가 서정적인 6~8줄 일기를 쓴다.

- 매일 아침(DIARY_HOUR, 기본 8시)에 **전날** 일기를 써서 텔레그램으로 보낸다. 기록이 없던 날은 조용히 넘어간다.
- 쓴 일기는 DB(diaries)에 저장한다. 같은 날을 다시 부르면 저장된 것을 보여 주고,
  그 사이 기록이 늘었거나 '다시 쓰기'를 하면 새로 쓴다.
- AI 가 실패하면(한도 초과 등) 정기 작업이 30분 뒤 다시 시도한다. 실패 알림은 하루 한 번만.
"""

from __future__ import annotations

import asyncio
import re
import logging
from collections.abc import Awaitable, Callable
from datetime import date, timedelta
from zoneinfo import ZoneInfo

from app.db.models import Diary, LifeLog, LifeLogQuery
from app.db.repository import Repository
from app.services.gemini_service import AIError, GeminiService
from app.timeutil import day_range, parse_iso

logger = logging.getLogger(__name__)

WEEKDAYS = "월화수목금토일"
OWN_WORDS_MAX = 400  # 프롬프트에 넣을 사용자 원문 길이 (기록 1건당)
FAIL_NOTIFIED_KEY = "diary_fail_notified"

Notify = Callable[[str], Awaitable[None]]


def day_title(day: date) -> str:
    return f"{day.year}년 {day.month}월 {day.day}일 {WEEKDAYS[day.weekday()]}요일"


def format_diary(diary: Diary) -> str:
    """텔레그램·알림용 글."""
    day = date.fromisoformat(diary.day)
    return f"📖 {day_title(day)}\n\n「{diary.title}」\n\n" + "\n\n".join(diary.paragraphs)


class DiaryService:
    def __init__(self, repo: Repository, gemini: GeminiService | None, tz: ZoneInfo):
        self.repo = repo
        self.gemini = gemini
        self.tz = tz
        self._lock = asyncio.Lock()  # 같은 날을 동시에 두 번 쓰지 않게

    def today(self) -> date:
        return parse_iso(self.repo.now(), self.tz).date()

    async def logs_for_day(self, day: date) -> list[LifeLog]:
        start, end = day_range(day, self.tz)
        return await self.repo.list_life_logs(LifeLogQuery(start=start, end=end, order="asc", limit=1000))

    async def get(self, day: date) -> Diary | None:
        return await self.repo.get_diary(day.isoformat())

    async def _own_words(self, logs: list[LifeLog]) -> dict[int, str]:
        """사용자가 직접 쓴 글·말한 내용(받아쓰기)을 기록별로. 루틴 버튼 같은 짧은 글은 그대로."""
        out: dict[int, str] = {}
        for raw_id in dict.fromkeys(log.raw_input_id for log in logs):
            raw = await self.repo.get_raw_input(raw_id)
            text = (raw.raw_text or "").strip() if raw else ""
            if text:
                out[raw_id] = text if len(text) <= OWN_WORDS_MAX else text[:OWN_WORDS_MAX] + "…"
        return out

    async def write(self, day: date, *, force: bool = False) -> tuple[Diary | None, bool]:
        """(일기, 새로 썼는지). 기록이 없으면 (None, False).

        저장된 일기가 있고 그 뒤로 기록 수가 그대로면 AI 를 부르지 않고 저장된 것을 돌려준다 (force 면 다시 씀).
        AI 실패는 AIError.
        """
        async with self._lock:
            logs = await self.logs_for_day(day)
            if not logs:
                return None, False
            saved = await self.get(day)
            if saved is not None and not force and saved.log_count == len(logs):
                return saved, False
            if self.gemini is None:
                raise AIError("AI 키(GEMINI_API_KEY)가 없어 일기를 쓸 수 없어요.")
            parsed = await self.gemini.diary(day=day, logs=logs, own_words=await self._own_words(logs))
            diary = await self.repo.save_diary(
                day.isoformat(), title=parsed.title, body="\n\n".join(parsed.paragraphs), log_count=len(logs)
            )
            return diary, True

    async def scheduled_run(self, notify: Notify, deliver: Callable[[Diary], Awaitable[None]] | None = None) -> None:
        """정기 작업: 어제 일기를 써서 보낸다. 실패하면 예외를 그대로 올려 다음 확인 때 다시 시도하게 한다."""
        yesterday = self.today() - timedelta(days=1)
        try:
            diary, _ = await self.write(yesterday)
        except AIError as exc:
            stamp = self.today().isoformat()
            if await self.repo.get_state(FAIL_NOTIFIED_KEY) != stamp:
                await self.repo.set_state(FAIL_NOTIFIED_KEY, stamp)
                await notify(f"📖 어제 일기를 쓰지 못했어요: {exc}\n잠시 뒤 다시 시도할게요. (/diary 어제 로 직접 써도 돼요)")
            raise
        if diary is None:
            logger.info("어제(%s)는 기록이 없어 일기를 건너뜀", yesterday)
            return
        if deliver is not None:  # 텔레그램 봇이 있으면 '다시 쓰기' 버튼과 함께
            await deliver(diary)
        else:
            await notify(format_diary(diary))


# ── /diary 인자 해석 ────────────────────────────

_REWRITE_WORDS = ("다시", "새로", "rewrite")
_DATE_PATTERNS = (
    re.compile(r"^(\d{4})[-./](\d{1,2})[-./](\d{1,2})$"),
    re.compile(r"^(\d{1,2})[-./](\d{1,2})$"),
    re.compile(r"^(\d{1,2})월\s*(\d{1,2})일?$"),
)


def parse_diary_arg(arg: str, today_: date) -> tuple[date | None, bool]:
    """'/diary' 뒤 글 → (날짜 또는 None=자동, 다시 쓰기 여부). 알아들을 수 없으면 ValueError.

    예) '' · '어제' · '오늘 다시' · '그제' · '12/3' · '12월 3일' · '2026-12-03'
    """
    words = arg.split()
    force = any(w in _REWRITE_WORDS for w in words)
    rest = " ".join(w for w in words if w not in _REWRITE_WORDS).strip()
    if not rest:
        return None, force
    relative = {"오늘": 0, "어제": 1, "그제": 2, "그저께": 2}
    if rest in relative:
        return today_ - timedelta(days=relative[rest]), force
    for pattern in _DATE_PATTERNS:
        m = pattern.match(rest)
        if not m:
            continue
        nums = [int(x) for x in m.groups()]
        try:
            if len(nums) == 3:
                return date(*nums), force
            day = date(today_.year, nums[0], nums[1])
        except ValueError as exc:
            raise ValueError("없는 날짜예요.") from exc
        if day > today_:  # '12/31' 을 1월에 쓰면 작년
            day = day.replace(year=day.year - 1)
        return day, force
    raise ValueError("날짜를 알아듣지 못했어요.")
