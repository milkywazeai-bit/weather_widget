"""Weekly candle signals on SOXX / SOXL (5- and 30-week SMAs of weekly closes)."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from enum import Enum

from .money import D


@dataclass
class Bar:
    day: date          # daily bar date, or week-ending (last trading) date for weekly bars
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal


@dataclass
class WeekBar(Bar):
    sma5: Decimal | None = None
    sma30: Decimal | None = None
    sma30_prev: Decimal | None = None

    @property
    def body_low(self) -> Decimal:
        return min(self.open, self.close)

    @property
    def body_high(self) -> Decimal:
        return max(self.open, self.close)


def to_weekly(daily: list[Bar]) -> list[WeekBar]:
    """Group daily bars by ISO week (Mon-Fri) and add 5/30-week SMAs of closes."""
    weeks: dict[tuple[int, int], list[Bar]] = {}
    for b in sorted(daily, key=lambda b: b.day):
        weeks.setdefault(b.day.isocalendar()[:2], []).append(b)
    out: list[WeekBar] = []
    for bars in weeks.values():
        out.append(WeekBar(
            day=bars[-1].day,
            open=D(bars[0].open),
            high=max(D(b.high) for b in bars),
            low=min(D(b.low) for b in bars),
            close=D(bars[-1].close),
        ))
    closes = [w.close for w in out]
    for i, w in enumerate(out):
        if i >= 4:
            w.sma5 = sum(closes[i - 4:i + 1]) / 5
        if i >= 29:
            w.sma30 = sum(closes[i - 29:i + 1]) / 30
        if i >= 30:
            w.sma30_prev = sum(closes[i - 30:i]) / 30
    return out


# ---- conditions (all on the candle BODY, i.e. open and close, ignoring wicks) ----

def enter_signal(w: WeekBar) -> bool:
    """Bearish candle whose whole body is below the 30-week line."""
    return w.sma30 is not None and w.close < w.open and w.body_high < w.sma30


def body_above_5(w: WeekBar) -> bool:
    return w.sma5 is not None and w.body_low > w.sma5


def close_below_5(w: WeekBar) -> bool:
    return w.sma5 is not None and w.close < w.sma5


def exit_signal(w: WeekBar) -> bool:
    """Whole body above the 30-week line AND the 30-week line not falling (post 256)."""
    return (
        w.sma30 is not None and w.sma30_prev is not None
        and w.body_low > w.sma30 and w.sma30 >= w.sma30_prev
    )


class Verdict(str, Enum):
    NONE = "none"          # nothing (idle and no entry)
    ENTER = "enter"        # start the windmill
    RUN = "run"            # below 5-week line: keep starting new stages
    HOLD = "hold"          # body straddles the 5-week line: keep previous run/pause state
    PAUSE = "pause"        # body above 5-week line: stop new stages, Make up 50%
    EXIT = "exit"          # body above rising/flat 30-week line: Make up 100%, finish


def judge(w: WeekBar, active: bool) -> Verdict:
    if not active:
        return Verdict.ENTER if enter_signal(w) else Verdict.NONE
    if exit_signal(w):
        return Verdict.EXIT
    if body_above_5(w):
        return Verdict.PAUSE
    if close_below_5(w):
        return Verdict.RUN
    return Verdict.HOLD


@dataclass
class CombinedVerdict:
    verdict: Verdict
    soxx: Verdict
    soxl: Verdict

    @property
    def disagree(self) -> bool:
        return self.soxx != self.soxl


def combine(soxx: WeekBar, soxl: WeekBar, active: bool, policy: str = "soxx") -> CombinedVerdict:
    """policy: 'soxx' (SOXX decides), 'both' (act only when both agree), 'either'."""
    a, b = judge(soxx, active), judge(soxl, active)
    if policy == "soxx":
        v = a
    elif policy == "both":
        v = a if a == b else (Verdict.HOLD if active else Verdict.NONE)
    elif policy == "either":
        order = [Verdict.EXIT, Verdict.ENTER, Verdict.PAUSE, Verdict.RUN, Verdict.HOLD, Verdict.NONE]
        v = min((a, b), key=order.index)
    else:
        raise ValueError(policy)
    return CombinedVerdict(v, a, b)
