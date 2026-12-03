"""Account-level windmill planner (one broker account, one symbol).

The planner is pure: it decides what should happen and returns OrderIntents.
A broker layer (paper or Meritz) executes them and reports fills back through
Stage.record_sell / Stage.record_buy, then calls after_close().
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from enum import Enum

from .calendar import is_trading_day, next_trading_day, trading_days_from
from .ladder import interval_for, split_qty
from .money import D, cents, floor_shares
from .signals import Verdict
from .stage import Stage, StageStatus


class Phase(str, Enum):
    IDLE = "idle"
    RUNNING = "running"     # new stages allowed (below the 5-week line)
    PAUSED = "paused"       # above the 5-week line: no new stages, Make up 50%
    EXITING = "exiting"     # Make up 100% in progress
    ENDED = "ended"


@dataclass
class Config:
    symbol: str = "SOXL"
    hold_ratio: Decimal = D("0.5")   # share of holdings never traded (position neutral)
    lots: int = 2                    # stages running at the same time
    late_entry: bool = False         # use the 2.5% floor interval from stage 1
    stagger_days: int = 3            # delay when two stages would start the same day
    makeup_days: int = 5
    loc_buffer: Decimal = D("1.10")  # LOC buy limit = prev close x buffer
    fast_fill: bool = True           # ladder price >= last close -> buy at last close next premarket


@dataclass
class OrderIntent:
    day: date
    kind: str            # sell_moc | buy_loc | buy_limit_gtc | buy_limit_fast | cancel_ladder | trim_ladder
    stage: int
    qty: int = 0
    limit: Decimal | None = None
    slot: int | None = None
    purpose: str = ""    # sell | ladder | makeup50 | makeup100


@dataclass
class _Plan:
    stage: int
    days: list[date]
    purpose: str         # makeup50 | makeup100
    amount: Decimal = D(0)   # makeup50: fixed total; makeup100: uses cash_left at run time


@dataclass
class Account:
    name: str
    holdings: int
    config: Config = field(default_factory=Config)
    phase: Phase = Phase.IDLE
    stages: list[Stage] = field(default_factory=list)
    pending_starts: list[tuple[date, int]] = field(default_factory=list)   # (start day, lot)
    waiting_lots: list[int] = field(default_factory=list)                  # freed lots while paused
    plans: list[_Plan] = field(default_factory=list)
    recycled: set[int] = field(default_factory=set)
    ladder_from: dict[int, date] = field(default_factory=dict)
    log: list[str] = field(default_factory=list)

    # ------------------------------------------------------------------ helpers
    def stage(self, number: int) -> Stage:
        return self.stages[number - 1]

    def _note(self, day: date, msg: str) -> None:
        self.log.append(f"{day.isoformat()} {msg}")

    def _start_days_taken(self) -> set[date]:
        return {s.sell_days[0] for s in self.stages} | {d for d, _ in self.pending_starts}

    def _schedule_start(self, day: date, lot: int) -> date:
        while day in self._start_days_taken():
            day = next_trading_day(day, self.config.stagger_days)
        self.pending_starts.append((day, lot))
        return day

    # ------------------------------------------------------------------ weekly
    def on_week_close(self, week_end: date, verdict: Verdict) -> None:
        """Apply the weekly verdict after the week's last close."""
        nxt = next_trading_day(week_end)
        if self.phase == Phase.IDLE:
            if verdict == Verdict.ENTER:
                managed = int((D(self.holdings) * (1 - self.config.hold_ratio)).to_integral_value())
                lots = split_qty(managed, self.config.lots)
                first = nxt
                for i, lot in enumerate(lots):
                    start = first if i == 0 else next_trading_day(first, 5 * i)
                    self.pending_starts.append((start, lot))
                self.phase = Phase.RUNNING
                self._note(week_end, f"ENTER: manage {managed} shares in lots {lots}")
            return
        if self.phase in (Phase.EXITING, Phase.ENDED):
            return

        if verdict == Verdict.EXIT:
            self._begin_exit(week_end)
        elif verdict == Verdict.PAUSE:
            if self.phase != Phase.PAUSED:
                self._note(week_end, "PAUSE: body above 5-week line, no new stages")
            self.phase = Phase.PAUSED
            # Pending (not yet started) recycled stages wait too.
            self.waiting_lots += [lot for _, lot in self.pending_starts]
            self.pending_starts = []
            self._plan_makeup50(nxt)
        elif verdict == Verdict.RUN:
            if self.phase == Phase.PAUSED:
                self._note(week_end, "RUN: back below 5-week line, stages resume")
            self.phase = Phase.RUNNING
            for lot in self.waiting_lots:
                self._schedule_start(nxt, lot)
            self.waiting_lots = []
        # HOLD: keep state

    def _plan_makeup50(self, start: date) -> None:
        active = {p.stage for p in self.plans if p.purpose == "makeup50" and p.days[-1] >= start}
        for s in self.stages:
            if s.status != StageStatus.BUYING or s.number in active:
                continue
            amt = s.makeup50_amount()
            if amt > 0:
                days = trading_days_from(start, self.config.makeup_days)
                self.plans.append(_Plan(s.number, days, "makeup50", amt))
                self._note(start, f"MAKEUP50 stage {s.number}: {cents(amt)} over {len(days)} days")

    def _begin_exit(self, week_end: date) -> None:
        start = next_trading_day(week_end)
        self.phase = Phase.EXITING
        self.pending_starts, self.waiting_lots = [], []
        self.plans = [p for p in self.plans if p.purpose != "makeup50"]
        days = trading_days_from(start, self.config.makeup_days)
        for s in self.stages:
            if s.status in (StageStatus.SELLING, StageStatus.BUYING):
                s.status = StageStatus.CLOSED
                for slot in s.slots:
                    slot.qty = slot.filled
            if s.cash_left > 0 and s.number not in {p.stage for p in self.plans if p.purpose == "makeup100"}:
                self.plans.append(_Plan(s.number, days, "makeup100"))
        self._note(week_end, "EXIT: cancel ladders, Make up 100% over 5 days")

    # ------------------------------------------------------------------ daily
    def plan_day(self, day: date, prev_close) -> list[OrderIntent]:
        """Orders to send for `day` (MOC sells, LOC buys). Ladder orders come from after_close."""
        if not is_trading_day(day):
            return []
        prev_close = D(prev_close)
        out: list[OrderIntent] = []

        if self.phase == Phase.EXITING:
            out.append(OrderIntent(day, "cancel_ladder", 0, purpose="makeup100"))

        # start stages due today
        due = sorted(l for d, l in self.pending_starts if d == day)
        self.pending_starts = [(d, l) for d, l in self.pending_starts if d != day]
        for lot in due:
            n = len(self.stages) + 1
            st = Stage(n, lot, interval_for(n, self.config.late_entry), trading_days_from(day, 5))
            self.stages.append(st)
            self._note(day, f"START stage {n}: {lot} sh, interval {st.interval}")

        for s in self.stages:
            q = s.sell_qty_for(day)
            if q:
                out.append(OrderIntent(day, "sell_moc", s.number, q, purpose="sell"))

        limit = cents(prev_close * self.config.loc_buffer)
        for p in self.plans:
            if day not in p.days:
                continue
            s = self.stage(p.stage)
            left = len([d for d in p.days if d >= day])
            if p.purpose == "makeup50":
                amount = min(p.amount / len(p.days), s.cash_left)
            else:
                amount = s.cash_left / left
            qty = floor_shares(amount, limit if p.purpose == "makeup50" else prev_close)
            qty = min(qty, floor_shares(s.cash_left, limit))
            if qty > 0:
                out.append(OrderIntent(day, "buy_loc", s.number, qty, limit, purpose=p.purpose))
        return out

    def after_close(self, day: date, close, check_missed: bool = True) -> list[OrderIntent]:
        """Update stages after the day's fills; returns ladder orders for the next session."""
        out: list[OrderIntent] = []
        nxt = next_trading_day(day)
        close = D(close)
        for s in self.stages:
            if check_missed and s.status == StageStatus.SELLING and day in s.sell_days:
                last = max(s.sell_days)
                if s.reschedule_missed(day, next_trading_day(last)):
                    self._note(day, f"MISSED sell stage {s.number}: window now ends {max(s.sell_days)}")
            if s.status == StageStatus.SELLING and s.sells_complete():
                s.build_ladder()
                self.ladder_from[s.number] = nxt
                self._note(day, f"LADDER stage {s.number}: avg {cents(s.avg_sell)} "
                                f"{[str(x.price) for x in s.slots]}")
                for sl in s.slots:
                    fast = self.config.fast_fill and sl.price >= close
                    out.append(OrderIntent(nxt, "buy_limit_fast" if fast else "buy_limit_gtc", s.number,
                                           sl.qty, close if fast else sl.price, sl.index, "ladder"))
            if s.status == StageStatus.BUYING:
                for idx, old, new in s.cap_ladder_to_cash():
                    out.append(OrderIntent(nxt, "trim_ladder", s.number, new, slot=idx, purpose="ladder"))
            if s.status == StageStatus.DONE and s.number not in self.recycled:
                self.recycled.add(s.number)
                lot = s.bought_qty
                self._note(day, f"DONE stage {s.number}: bought back {lot} sh, "
                                f"cash left {cents(s.cash_left)}")
                if self.phase == Phase.RUNNING:
                    start = self._schedule_start(nxt, lot)
                    self._note(day, f"  next stage with {lot} sh starts {start}")
                elif self.phase == Phase.PAUSED:
                    self.waiting_lots.append(lot)

        if self.phase == Phase.EXITING:
            last = max((p.days[-1] for p in self.plans if p.purpose == "makeup100"), default=day)
            if day >= last:
                self.phase = Phase.ENDED
                self.plans = []
                self._note(day, "ENDED")
        self.plans = [p for p in self.plans if p.days[-1] > day or p.purpose == "makeup100"]
        return out

    # ------------------------------------------------------------------ reporting
    @property
    def profit_cash(self) -> Decimal:
        return sum((s.cash_left for s in self.stages if s.status in (StageStatus.DONE,)), D(0))

    def position(self) -> dict:
        """Shares held = holdings - sold + bought; cash from the strategy."""
        sold = sum(s.sold_qty for s in self.stages)
        bought = sum(s.bought_qty for s in self.stages)
        cash = sum((s.cash_left for s in self.stages), D(0))
        return {"shares": self.holdings - sold + bought, "cash": cash, "sold": sold, "bought": bought}
