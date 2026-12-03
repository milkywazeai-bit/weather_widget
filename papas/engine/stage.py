"""One windmill stage: 5-day MOC sell, then a 5-slot limit buy-back ladder."""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from decimal import ROUND_CEILING, Decimal
from enum import Enum

from .ladder import SLOTS, ladder_prices, split_qty
from .money import D, cents


class StageStatus(str, Enum):
    SELLING = "selling"     # 5-day MOC sell window in progress
    BUYING = "buying"       # ladder orders working
    DONE = "done"           # all ladder slots filled; lot freed for the next stage
    CLOSED = "closed"       # closed by Make up 100% (exit)


@dataclass
class Fill:
    day: date
    qty: int
    price: Decimal
    kind: str  # "sell", "ladder", "makeup50", "makeup100"
    slot: int | None = None

    @property
    def amount(self) -> Decimal:
        return D(self.price) * self.qty


@dataclass
class Slot:
    index: int          # 1..5
    price: Decimal
    qty: int            # target qty (may be trimmed by the cash cap)
    filled: int = 0

    @property
    def open_qty(self) -> int:
        return max(self.qty - self.filled, 0)


@dataclass
class Stage:
    number: int
    lot: int                      # shares assigned to this stage
    interval: Decimal
    sell_days: list[date]         # the 5 trading days of the MOC sell window
    status: StageStatus = StageStatus.SELLING
    fills: list[Fill] = field(default_factory=list)
    slots: list[Slot] = field(default_factory=list)

    # ---- selling -------------------------------------------------------
    @property
    def daily_sell_qty(self) -> list[int]:
        return split_qty(self.lot, len(self.sell_days))

    def sell_qty_for(self, day: date) -> int:
        if self.status != StageStatus.SELLING or day not in self.sell_days:
            return 0
        if any(f.kind == "sell" and f.day == day for f in self.fills):
            return 0
        return self.daily_sell_qty[self.sell_days.index(day)]

    def record_sell(self, day: date, qty: int, price) -> None:
        self.fills.append(Fill(day, qty, D(price), "sell"))

    @property
    def sold_qty(self) -> int:
        return sum(f.qty for f in self.fills if f.kind == "sell")

    @property
    def proceeds(self) -> Decimal:
        return sum((f.amount for f in self.fills if f.kind == "sell"), D(0))

    @property
    def avg_sell(self) -> Decimal | None:
        return self.proceeds / self.sold_qty if self.sold_qty else None

    def reschedule_missed(self, day: date, next_day: date) -> bool:
        """A sell day passed without a fill (skipped approval, rejected order...): move it to the end."""
        if self.status != StageStatus.SELLING or day not in self.sell_days:
            return False
        if any(f.kind == "sell" and f.day == day for f in self.fills):
            return False
        self.sell_days.remove(day)
        last = max([next_day] + self.sell_days)
        self.sell_days.append(last if last not in self.sell_days else next_day)
        self.sell_days.sort()
        return True

    def sells_complete(self) -> bool:
        return all(any(f.kind == "sell" and f.day == d for f in self.fills) for d in self.sell_days)

    def build_ladder(self) -> list[Slot]:
        """Freeze the average and create the 5 buy-back slots (sold qty split in 5)."""
        assert self.avg_sell is not None, "no sells recorded"
        prices = ladder_prices(self.avg_sell, self.interval, SLOTS)
        qtys = split_qty(self.sold_qty, SLOTS)
        self.slots = [Slot(i + 1, p, q) for i, (p, q) in enumerate(zip(prices, qtys))]
        self.status = StageStatus.BUYING
        return self.slots

    # ---- buying --------------------------------------------------------
    def record_buy(self, day: date, qty: int, price, kind: str = "ladder", slot: int | None = None) -> None:
        self.fills.append(Fill(day, qty, D(price), kind, slot))
        if kind == "ladder" and slot is not None:
            self.slots[slot - 1].filled += qty
        if self.status == StageStatus.BUYING and self.slots and all(s.open_qty == 0 for s in self.slots):
            self.status = StageStatus.DONE

    @property
    def bought_qty(self) -> int:
        return sum(f.qty for f in self.fills if f.kind != "sell")

    @property
    def spent(self) -> Decimal:
        return sum((f.amount for f in self.fills if f.kind != "sell"), D(0))

    @property
    def cash_left(self) -> Decimal:
        return self.proceeds - self.spent

    @property
    def open_ladder(self) -> list[Slot]:
        return [s for s in self.slots if s.open_qty > 0]

    # ---- make up -------------------------------------------------------
    def makeup50_amount(self) -> Decimal:
        """Original rule (post 256): top up spending to 50% of sell proceeds."""
        return max(self.proceeds * D("0.5") - self.spent, D(0))

    def makeup100_amount(self) -> Decimal:
        return max(self.cash_left, D(0))

    def cap_ladder_to_cash(self) -> list[tuple[int, int, int]]:
        """Trim open slots (deepest first) so they can't spend more than cash_left.

        Returns [(slot_index, old_qty, new_qty)] for slots whose qty changed.
        """
        changes = []
        budget = self.cash_left
        need = sum(s.price * s.open_qty for s in self.open_ladder)
        for s in sorted(self.open_ladder, key=lambda s: s.index, reverse=True):
            if need <= budget:
                break
            over = need - budget
            cut = min(s.open_qty, int((over / s.price).to_integral_value(rounding=ROUND_CEILING)))
            if cut:
                old = s.qty
                s.qty -= cut
                need -= s.price * cut
                changes.append((s.index, old, s.qty))
        if self.status == StageStatus.BUYING and self.slots and all(s.open_qty == 0 for s in self.slots):
            self.status = StageStatus.DONE
        return changes

    # ---- metrics (same as the author's sheet) ---------------------------
    def slot_profit(self, f: Fill) -> Decimal:
        return (self.avg_sell - f.price) * f.qty

    @property
    def realized_profit(self) -> Decimal:
        """Profit on shares bought back at or below what they were sold for."""
        if not self.avg_sell:
            return D(0)
        return sum((self.slot_profit(f) for f in self.fills if f.kind != "sell"), D(0))

    @property
    def coverage(self) -> Decimal | None:
        """대응률: deepest ladder price / average sell price."""
        if not self.slots or not self.avg_sell:
            return None
        return self.slots[-1].price / self.avg_sell

    def summary(self) -> dict:
        return {
            "stage": self.number,
            "status": self.status.value,
            "interval": str(self.interval),
            "sold": self.sold_qty,
            "avg_sell": str(cents(self.avg_sell)) if self.avg_sell else None,
            "bought": self.bought_qty,
            "cash_left": str(cents(self.cash_left)),
            "profit": str(cents(self.realized_profit)),
            "ladder": [(s.index, str(s.price), s.qty, s.filled) for s in self.slots],
        }
