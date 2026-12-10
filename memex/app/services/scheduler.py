"""정기 작업: 월 1회(매월 1일 9시 카테고리 점검), 하루 1회(새벽 4시 드라이브 백업).

- 정확한 시각에 맞춰 자는 대신 **주기적으로 확인**한다: 서버가 꺼져 있다 켜져도 그날/그달 작업을 놓치지 않는다.
- 이미 했는지는 DB(app_state)에 'YYYY-MM' 또는 'YYYY-MM-DD' 로 남겨 재시작해도 두 번 돌지 않는다.
- 작업이 실패하면 표시를 남기지 않아 다음 확인 때 다시 시도한다.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Awaitable, Callable
from datetime import datetime
from zoneinfo import ZoneInfo

from app.timeutil import parse_iso

logger = logging.getLogger(__name__)

CHECK_INTERVAL = 3600  # 초


class MonthlyTask:
    period = "month"

    def __init__(
        self,
        repo,
        tz: ZoneInfo,
        *,
        key: str,
        job: Callable[[], Awaitable[None]],
        day: int = 1,
        hour: int = 9,
        check_interval: float = CHECK_INTERVAL,
    ):
        self.repo = repo
        self.tz = tz
        self.key = key
        self.job = job
        self.day = day
        self.hour = hour
        self.check_interval = check_interval
        self._task: asyncio.Task | None = None

    def _now(self) -> datetime:
        return parse_iso(self.repo.now(), self.tz)

    def stamp(self, now: datetime) -> str:
        return now.strftime("%Y-%m" if self.period == "month" else "%Y-%m-%d")

    def due(self, now: datetime, last_done: str | None) -> bool:
        start = now.replace(hour=self.hour, minute=0, second=0, microsecond=0)
        if self.period == "month":
            start = start.replace(day=self.day)
        return now >= start and last_done != self.stamp(now)

    async def run_if_due(self) -> bool:
        """할 때가 됐으면 실행하고 True."""
        now = self._now()
        if not self.due(now, await self.repo.get_state(self.key)):
            return False
        try:
            await self.job()
        except Exception:
            logger.exception("정기 작업 실패 (%s) — 다음 확인 때 다시 시도", self.key)
            return False
        await self.repo.set_state(self.key, self.stamp(now))
        return True

    async def _loop(self) -> None:
        while True:
            try:
                await self.run_if_due()
            except Exception:  # DB 오류 등으로 루프가 죽지 않게
                logger.exception("정기 작업 확인 실패 (%s)", self.key)
            await asyncio.sleep(self.check_interval)

    def start(self) -> None:
        if self._task is None:
            self._task = asyncio.create_task(self._loop(), name=f"{self.period}:{self.key}")

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
            self._task = None


class DailyTask(MonthlyTask):
    """하루 1회, hour 시 이후 처음 확인할 때 실행."""

    period = "day"

    def __init__(self, repo, tz: ZoneInfo, *, key: str, job, hour: int = 4, check_interval: float = 1800):
        super().__init__(repo, tz, key=key, job=job, hour=hour, check_interval=check_interval)
