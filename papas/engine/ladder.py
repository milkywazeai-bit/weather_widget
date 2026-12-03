"""Buy-back ladder: geometric prices below the 5-day average sell price."""
from __future__ import annotations

from decimal import Decimal

from .money import D, cents

# Interval by stage number (1-based). Stage 6 and later use the floor value.
STAGE_INTERVALS = {1: D("0.05"), 2: D("0.045"), 3: D("0.04"), 4: D("0.035"), 5: D("0.03")}
FLOOR_INTERVAL = D("0.025")
SLOTS = 5


def interval_for(stage_no: int, late_entry: bool = False) -> Decimal:
    if late_entry:
        return FLOOR_INTERVAL
    return STAGE_INTERVALS.get(stage_no, FLOOR_INTERVAL)


def ladder_prices(avg_sell: Decimal, interval: Decimal, slots: int = SLOTS) -> list[Decimal]:
    """k-th price = round(avg * (1-interval)^k) with the UNROUNDED average.

    Verified against the author's sheet (stage 1: avg 93.0225 @5% -> 4th slot 75.77,
    which chained rounding would give as 75.76).
    """
    r = 1 - D(interval)
    avg = D(avg_sell)
    return [cents(avg * r ** k) for k in range(1, slots + 1)]


def split_qty(total: int, parts: int = SLOTS) -> list[int]:
    """Split shares as evenly as possible, extra shares on the earliest parts."""
    base, extra = divmod(int(total), parts)
    return [base + (1 if i < extra else 0) for i in range(parts)]
