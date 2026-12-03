"""Paper broker + replay: fills intents against daily OHLC bars.

Fill model
- MOC sell / LOC buy: at the close (LOC only if close <= limit).
- Ladder limit buy (GTC): if low <= limit, fills at min(open, limit).
- Fast fill (limit = last close, next premarket): same rule for one day, then the
  order reverts to a normal GTC at the ladder price.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date

from .account import Account, OrderIntent
from .money import D
from .signals import Bar, Verdict, WeekBar, combine
from .stage import StageStatus


@dataclass
class _Ladder:
    stage: int
    slot: int
    limit: object
    active_from: date
    fast: bool


@dataclass
class PaperRunner:
    account: Account
    ladders: list[_Ladder] = field(default_factory=list)
    fills: list[tuple] = field(default_factory=list)

    def _queue(self, intents: list[OrderIntent]) -> None:
        for it in intents:
            if it.kind in ("buy_limit_gtc", "buy_limit_fast"):
                self.ladders.append(_Ladder(it.stage, it.slot, D(it.limit), it.day, it.kind == "buy_limit_fast"))

    def run_day(self, bar: Bar, prev_close) -> None:
        acct = self.account
        day = bar.day
        intents = acct.plan_day(day, prev_close)
        if any(i.kind == "cancel_ladder" for i in intents):
            self.ladders = []
        for it in intents:
            st = acct.stage(it.stage) if it.stage else None
            if it.kind == "sell_moc":
                st.record_sell(day, it.qty, bar.close)
                self.fills.append((day, it.stage, "sell", it.qty, bar.close))
            elif it.kind == "buy_loc" and D(bar.close) <= it.limit:
                st.record_buy(day, it.qty, bar.close, it.purpose)
                self.fills.append((day, it.stage, it.purpose, it.qty, bar.close))

        keep = []
        for lo in self.ladders:
            st = acct.stage(lo.stage)
            slot = st.slots[lo.slot - 1]
            if st.status != StageStatus.BUYING or slot.open_qty == 0:
                continue
            if day < lo.active_from:
                keep.append(lo)
                continue
            if D(bar.low) <= lo.limit:
                px = min(D(bar.open), lo.limit)
                qty = min(slot.open_qty, int(st.cash_left // px))
                if qty > 0:
                    st.record_buy(day, qty, px, "ladder", lo.slot)
                    self.fills.append((day, lo.stage, f"ladder{lo.slot}", qty, px))
            if slot.open_qty > 0 and st.status == StageStatus.BUYING:
                if lo.fast:  # fast order expires after its day; fall back to ladder price
                    lo = _Ladder(lo.stage, lo.slot, slot.price, day, False)
                keep.append(lo)
        self.ladders = keep
        self._queue(acct.after_close(day, bar.close))


def replay(account: Account, daily: list[Bar], soxx_weeks: list[WeekBar], soxl_weeks: list[WeekBar],
           policy: str = "soxx", start: date | None = None) -> PaperRunner:
    """Run the account day by day; judge weekly bars after each week's last trading day."""
    runner = PaperRunner(account)
    wx = {w.day: w for w in soxx_weeks}
    wl = {w.day: w for w in soxl_weeks}
    prev = None
    for bar in sorted(daily, key=lambda b: b.day):
        if start and bar.day < start:
            prev = bar.close
            continue
        if prev is not None:
            runner.run_day(bar, prev)
        prev = bar.close
        if bar.day in wx and bar.day in wl:
            active = account.phase.value not in ("idle",)
            v = combine(wx[bar.day], wl[bar.day], active, policy)
            if v.verdict not in (Verdict.NONE,):
                account.on_week_close(bar.day, v.verdict)
    return runner
