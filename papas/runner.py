"""계좌별 하루 일과: 아침 주문 → 장마감 뒤 체결 반영 → 토요일 주봉 판정.

모드
- paper : 실주문 없음. PaperBroker 가 실제 일봉으로 체결을 가정.
- semi  : 주문안을 만들어 두고 텔레그램 [승인] 을 받아야 메리츠로 보냄.
- auto  : 바로 메리츠로 보냄.
"""
from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path

from .brokers import NY, Exec, LiveBroker, Order, PaperBroker
from .engine.account import Account, Config, OrderIntent, Phase
from .engine.calendar import is_trading_day, next_trading_day, trading_days_between
from .engine.money import D, cents
from .engine.signals import Bar, combine, to_weekly
from .engine.stage import StageStatus
from .engine.store import account_from_dict, account_to_dict, load_json, save_json
from .meritz import Candle

log = logging.getLogger("runner")
MODES = ("paper", "semi", "auto")


@dataclass
class AccountRuntime:
    account: Account
    mode: str = "paper"
    book: list[Order] = field(default_factory=list)
    pending: list[dict] = field(default_factory=list)     # 다음 거래일에 낼 사다리 주문 (intent dict)
    synced: set[str] = field(default_factory=set)        # 반영한 체결 키
    awaiting: list[int] = field(default_factory=list)    # semi: 승인 대기 주문 id
    start_day: date | None = None

    def to_dict(self) -> dict:
        return {"engine": account_to_dict(self.account), "mode": self.mode,
                "book": [o.to_dict() for o in self.book], "pending": self.pending,
                "synced": sorted(self.synced), "awaiting": self.awaiting,
                "start_day": self.start_day.isoformat() if self.start_day else None}

    @staticmethod
    def from_dict(d: dict) -> "AccountRuntime":
        return AccountRuntime(account_from_dict(d["engine"]), d.get("mode", "paper"),
                              [Order.from_dict(o) for o in d.get("book", [])], d.get("pending", []),
                              set(d.get("synced", [])), d.get("awaiting", []),
                              date.fromisoformat(d["start_day"]) if d.get("start_day") else None)


def _intent_to_dict(i: OrderIntent) -> dict:
    return {"day": i.day.isoformat(), "kind": i.kind, "stage": i.stage, "qty": i.qty,
            "limit": str(i.limit) if i.limit is not None else None, "slot": i.slot, "purpose": i.purpose}


def _intent_from_dict(d: dict) -> OrderIntent:
    return OrderIntent(date.fromisoformat(d["day"]), d["kind"], d["stage"], d["qty"],
                       Decimal(d["limit"]) if d.get("limit") is not None else None, d.get("slot"), d["purpose"])


class Runner:
    def __init__(self, data_dir: Path, brokers: dict[str, object], market=None, policy: str = "soxx",
                 symbol: str = "SOXL", symbol_market: str = "AX", signal_symbol: str = "SOXX",
                 signal_market: str = "OQ"):
        self.data_dir = Path(data_dir)
        self.brokers = brokers              # name -> LiveBroker (paper 모드에서도 잔고 조회용으로 쓸 수 있음)
        self.market = market                # MeritzClient (일봉 조회용)
        self.policy = policy
        self.symbol, self.symbol_market = symbol, symbol_market
        self.signal_symbol, self.signal_market = signal_symbol, signal_market
        self.halted = False
        self.accounts: dict[str, AccountRuntime] = {}
        self.signals: list[dict] = []
        self.candles: dict[str, dict[date, Candle]] = {}
        self.load()

    # ------------------------------------------------------------------ 저장
    @property
    def state_path(self) -> Path:
        return self.data_dir / "state.json"

    def load(self) -> None:
        st = load_json(self.state_path, {}) or {}
        self.halted = st.get("halted", False)
        self.signals = st.get("signals", [])
        self.accounts = {k: AccountRuntime.from_dict(v) for k, v in st.get("accounts", {}).items()}

    def save(self) -> None:
        save_json(self.state_path, {"halted": self.halted, "signals": self.signals[-200:],
                                    "accounts": {k: v.to_dict() for k, v in self.accounts.items()},
                                    "saved_at": datetime.now(NY).isoformat()})

    def event(self, acct: str, kind: str, text: str, **extra) -> None:
        rec = {"t": datetime.now(NY).isoformat(timespec="seconds"), "account": acct, "kind": kind,
               "text": text, **extra}
        self.data_dir.mkdir(parents=True, exist_ok=True)
        with open(self.data_dir / "events.jsonl", "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False, default=str) + "\n")
        log.info("EVENT %s", rec)

    # ------------------------------------------------------------------ 계좌 관리
    def ensure_account(self, name: str, mode: str = "paper", config: Config | None = None) -> AccountRuntime:
        if name not in self.accounts:
            self.accounts[name] = AccountRuntime(Account(name, 0, config or Config()), mode)
        return self.accounts[name]

    def set_mode(self, name: str, mode: str) -> None:
        assert mode in MODES
        rt = self.accounts[name]
        if rt.mode != mode:
            if rt.account.phase not in (Phase.IDLE, Phase.ENDED):
                live_orders = [o for o in rt.book if o.status == "sent" and o.kind == "buy_limit_gtc"]
                if live_orders and (rt.mode == "paper") != (mode == "paper"):
                    raise ValueError("풍차가 도는 중에는 모의↔실전 전환을 할 수 없어요. 끝난 뒤 바꾸세요.")
            self.event(name, "mode", f"모드 {rt.mode} → {mode}")
            rt.mode = mode
            self.save()

    def broker(self, rt: AccountRuntime):
        if rt.mode == "paper":
            return PaperBroker(self.candles.get(self.symbol, {}))
        return self.brokers[rt.account.name]

    # ------------------------------------------------------------------ 시세
    def refresh_candles(self, today: date, days: int = 420) -> None:
        for sym, mkt in ((self.symbol, self.symbol_market), (self.signal_symbol, self.signal_market)):
            rows = self.market.daily_candles(sym, mkt, today - timedelta(days=days), today)
            self.candles[sym] = {c.day: c for c in rows}

    def close_on(self, day: date) -> Decimal | None:
        c = self.candles.get(self.symbol, {}).get(day)
        return c.close if c else None

    def prev_close(self, day: date) -> Decimal | None:
        past = [d for d in self.candles.get(self.symbol, {}) if d < day]
        return self.candles[self.symbol][max(past)].close if past else None

    # ------------------------------------------------------------------ 아침: 주문
    def morning(self, day: date) -> dict[str, list[Order]]:
        """그날 낼 주문을 만든다. paper/auto 는 바로 보내고 semi 는 승인 대기로 둔다."""
        out: dict[str, list[Order]] = {}
        if not is_trading_day(day):
            return out
        pc = self.prev_close(day)
        for name, rt in self.accounts.items():
            acct = rt.account
            if acct.phase in (Phase.IDLE, Phase.ENDED) and not acct.pending_starts:
                continue
            intents = [_intent_from_dict(p) for p in rt.pending]
            rt.pending = []
            if pc is None:
                self.event(name, "error", "전일 종가가 없어 오늘 주문을 만들지 못했어요")
                continue
            intents += acct.plan_day(day, pc)
            if self.halted:
                self.event(name, "halt", f"비상정지 중이라 주문 {len(intents)}건을 보내지 않았어요")
                rt.pending = [_intent_to_dict(i) for i in intents if i.kind.startswith("buy_limit")]
                continue
            orders = self._to_orders(rt, intents, day)
            orders += self._renewals(rt, day)
            out[name] = orders
            if rt.mode == "semi":
                rt.awaiting = [o.id for o in orders]
                self.event(name, "await", f"승인 대기 {len(orders)}건")
            else:
                self.send(name, [o.id for o in orders])
        self.save()
        return out

    def _next_id(self, rt: AccountRuntime) -> int:
        return max((o.id for o in rt.book), default=0) + 1

    def _to_orders(self, rt: AccountRuntime, intents: list[OrderIntent], day: date) -> list[Order]:
        orders = []
        br = None
        for it in intents:
            if it.kind == "cancel_ladder":
                br = br or self.broker(rt)
                for o in rt.book:
                    if o.kind.startswith("buy_limit") and o.status in ("sent", "unknown"):
                        br.cancel(o)
                self.event(rt.account.name, "cancel", "종료: 남은 사다리 주문 취소")
                continue
            if it.kind == "trim_ladder":
                br = br or self.broker(rt)
                st = rt.account.stage(it.stage)
                slot = st.slots[it.slot - 1]
                for o in rt.book:
                    if o.stage == it.stage and o.slot == it.slot and o.status == "sent" and o.kind.startswith("buy_limit"):
                        br.cancel(o)
                if slot.open_qty > 0:
                    o = Order(self._next_id(rt), day, "buy_limit_gtc", it.stage, slot.open_qty, slot.price,
                              it.slot, "ladder")
                    rt.book.append(o)
                    orders.append(o)
                continue
            if it.qty <= 0:
                continue
            o = Order(self._next_id(rt), day, it.kind, it.stage, it.qty, it.limit, it.slot, it.purpose)
            rt.book.append(o)
            orders.append(o)
        return orders

    def _renewals(self, rt: AccountRuntime, day: date) -> list[Order]:
        """기간잔량 기간이 끝났는데 아직 다 못 산 칸은 남은 수량으로 다시 건다."""
        out = []
        for o in rt.book:
            if o.kind != "buy_limit_gtc" or o.status != "sent" or not o.end or o.end >= day:
                continue
            o.status = "expired"
            st = rt.account.stage(o.stage)
            slot = st.slots[o.slot - 1]
            if st.status == StageStatus.BUYING and slot.open_qty > 0:
                n = Order(self._next_id(rt), day, "buy_limit_gtc", o.stage, slot.open_qty, slot.price, o.slot, "ladder")
                rt.book.append(n)
                out.append(n)
        return out

    def send(self, name: str, ids: list[int]) -> list[Order]:
        rt = self.accounts[name]
        br = self.broker(rt)
        sent = []
        for o in rt.book:
            if o.id in ids and o.status == "planned":
                br.place(o)
                sent.append(o)
                self.event(name, "order", self.describe(o), status=o.status, msg=o.msg)
        rt.awaiting = [i for i in rt.awaiting if i not in ids]
        self.save()
        return sent

    def reject(self, name: str, ids: list[int]) -> None:
        rt = self.accounts[name]
        for o in rt.book:
            if o.id in ids and o.status == "planned":
                o.status = "skipped"
                if o.kind.startswith("buy_limit"):     # 사다리 칸은 다음 날 다시 묻는다
                    rt.pending.append(_intent_to_dict(OrderIntent(next_trading_day(o.day), o.kind, o.stage,
                                                                  o.qty, o.limit, o.slot, o.purpose)))
        rt.awaiting = [i for i in rt.awaiting if i not in ids]
        self.event(name, "skip", f"승인 안 함 {len(ids)}건")
        self.save()

    @staticmethod
    def describe(o: Order) -> str:
        what = {"sell_moc": "MOC 매도", "buy_loc": "LOC 매수", "buy_limit_gtc": "지정가 매수(기간잔량)",
                "buy_limit_fast": "지정가 매수(당일)"}[o.kind]
        px = f" @{o.limit}" if o.limit is not None else ""
        tag = {"sell": "", "ladder": f" 사다리{o.slot}", "makeup50": " Make up 50%", "makeup100": " Make up 100%"}
        return f"{o.stage}회차{tag.get(o.purpose, '')} {what} {o.qty}주{px}"

    # ------------------------------------------------------------------ 저녁: 체결 반영
    def evening(self, day: date) -> None:
        if not is_trading_day(day):
            return
        close = self.close_on(day)
        for name, rt in self.accounts.items():
            acct = rt.account
            if acct.phase == Phase.IDLE and not rt.book:
                continue
            # 승인 안 된 주문은 오늘로 끝
            for o in rt.book:
                if o.id in rt.awaiting and o.status == "planned":
                    o.status = "skipped"
            rt.awaiting = []
            try:
                self._sync(rt, day)
            except Exception as e:
                log.exception("sync %s", name)
                self.event(name, "error", f"체결 조회 실패: {e}")
                continue
            self._missed_sells(rt, day)
            if close is None:
                self.event(name, "error", "오늘 종가가 없어 마감 처리를 내일로 미뤘어요")
                continue
            intents = acct.after_close(day, close, check_missed=False)
            intents += self._fast_fallbacks(rt, day)
            rt.pending += [_intent_to_dict(i) for i in intents]
        self.save()

    def _sync(self, rt: AccountRuntime, day: date) -> None:
        br = self.broker(rt)
        start = rt.start_day or day
        execs = br.executions(day, day, rt.book) if br.paper else br.executions(start, day)
        for e in sorted(execs, key=lambda e: (e.day, e.key)):
            if e.key in rt.synced:
                continue
            rt.synced.add(e.key)
            self._attribute(rt, e)

    def _attribute(self, rt: AccountRuntime, e: Exec) -> None:
        acct = rt.account
        if e.side == "SELL":
            sells = [o for o in rt.book if o.kind == "sell_moc" and o.day == e.day and o.filled < o.qty
                     and o.status in ("sent", "unknown")]
            left = e.qty
            for o in sorted(sells, key=lambda o: o.stage):
                q = min(left, o.qty - o.filled)
                if q <= 0:
                    continue
                acct.stage(o.stage).record_sell(e.day, q, e.price)
                o.filled += q
                if o.filled >= o.qty:
                    o.status = "done"
                left -= q
            if left:
                self.event(acct.name, "other", f"장부에 없는 매도 체결 {left}주 @{e.price}")
            return
        cands = [o for o in rt.book if o.kind.startswith("buy") and o.limit is not None
                 and D(o.limit) == D(e.order_price) and o.filled < o.qty and o.status in ("sent", "unknown", "cancelled")]
        left = e.qty
        for o in sorted(cands, key=lambda o: (o.status != "sent", o.id)):
            q = min(left, o.qty - o.filled)
            if q <= 0:
                continue
            st = acct.stage(o.stage)
            if o.purpose == "ladder":
                q = min(q, st.slots[o.slot - 1].open_qty)
                if q <= 0:
                    continue
                st.record_buy(e.day, q, e.price, "ladder", o.slot)
            else:
                st.record_buy(e.day, q, e.price, o.purpose)
            o.filled += q
            if o.filled >= o.qty:
                o.status = "done"
            left -= q
            self.event(acct.name, "fill", f"{self.describe(o)} → {q}주 @{cents(e.price)}")
        if left:
            self.event(acct.name, "other", f"장부에 없는 매수 체결 {left}주 @{e.price} (주문가 {e.order_price})")

    def _missed_sells(self, rt: AccountRuntime, day: date) -> None:
        """매도일에 체결이 없으면: 주문을 못 냈거나(거절·미승인) 하루가 지나도 체결이 안 보이면 하루 뒤로 미룬다."""
        acct = rt.account
        for st in acct.stages:
            if st.status != StageStatus.SELLING:
                continue
            for d in [x for x in st.sell_days if x <= day]:
                if any(f.kind == "sell" and f.day == d for f in st.fills):
                    continue
                orders = [o for o in rt.book if o.kind == "sell_moc" and o.stage == st.number and o.day == d]
                not_sent = not orders or all(o.status in ("failed", "skipped", "planned") for o in orders)
                stale = trading_days_between(d, day) >= 1
                if not_sent or stale:
                    last = max(st.sell_days)
                    if st.reschedule_missed(d, next_trading_day(last)):
                        self.event(acct.name, "missed", f"{st.number}회차 {d} 매도가 안 돼 하루 미룸 → {max(st.sell_days)}까지")

    def _fast_fallbacks(self, rt: AccountRuntime, day: date) -> list[OrderIntent]:
        """당일 지정가(전일 종가)로 못 산 칸은 다음 날부터 원래 사다리 가격 기간잔량으로."""
        out = []
        for o in rt.book:
            if o.kind == "buy_limit_fast" and o.day == day and o.status in ("sent", "skipped") and o.filled < o.qty:
                st = rt.account.stage(o.stage)
                slot = st.slots[o.slot - 1]
                if st.status == StageStatus.BUYING and slot.open_qty > 0:
                    out.append(OrderIntent(next_trading_day(day), "buy_limit_gtc", o.stage, slot.open_qty,
                                           slot.price, o.slot, "ladder"))
                o.status = "expired" if o.status == "sent" else o.status
        return out

    # ------------------------------------------------------------------ 토요일: 주봉
    def weekly(self, week_end: date) -> dict:
        """week_end 가 끝난 주의 주봉으로 판정 (금요일 휴장이면 그 주 마지막 거래일)."""
        soxx = to_weekly([Bar(c.day, c.open, c.high, c.low, c.close)
                          for c in self.candles.get(self.signal_symbol, {}).values()])
        soxl = to_weekly([Bar(c.day, c.open, c.high, c.low, c.close)
                          for c in self.candles.get(self.symbol, {}).values()])
        wx = [w for w in soxx if w.day <= week_end]
        wl = [w for w in soxl if w.day <= week_end]
        if not wx or not wl or wx[-1].day.isocalendar()[:2] != week_end.isocalendar()[:2]:
            raise RuntimeError("이번 주 주봉 데이터가 아직 없어요")
        x, l = wx[-1], wl[-1]
        info = {"week": x.day.isoformat(), "soxx": _wb(x), "soxl": _wb(l), "verdicts": {}}
        for name, rt in self.accounts.items():
            acct = rt.account
            active = acct.phase not in (Phase.IDLE, Phase.ENDED)
            cv = combine(x, l, active, self.policy)
            info["verdicts"][name] = {"verdict": cv.verdict.value, "soxx": cv.soxx.value, "soxl": cv.soxl.value,
                                      "disagree": cv.disagree}
            if acct.phase == Phase.ENDED:
                continue
            if acct.phase == Phase.IDLE and cv.verdict.value == "enter":
                acct.holdings = self._holdings(rt)
                rt.start_day = next_trading_day(x.day)
            before = acct.phase
            acct.on_week_close(x.day, cv.verdict)
            if acct.phase != before or cv.verdict.value in ("enter", "pause", "exit"):
                self.event(name, "signal", f"주봉 판정 {cv.verdict.value} (SOXX {cv.soxx.value}, SOXL {cv.soxl.value}) "
                                           f"→ {acct.phase.value}")
        self.signals.append(info)
        self.save()
        return info

    def _holdings(self, rt: AccountRuntime) -> int:
        if rt.mode == "paper":
            return rt.account.holdings
        return self.brokers[rt.account.name].holdings()

    def reset_account(self, name: str) -> None:
        """풍차가 끝난(ENDED) 계좌를 다음 하락장을 위해 대기 상태로."""
        rt = self.accounts[name]
        if rt.account.phase not in (Phase.ENDED, Phase.IDLE):
            raise ValueError("진행 중에는 초기화할 수 없어요")
        cfg, holdings = rt.account.config, rt.account.holdings
        self.event(name, "reset", "다음 하락장 대기로 초기화")
        self.accounts[name] = AccountRuntime(Account(name, holdings, cfg), rt.mode)
        self.save()


def _wb(w) -> dict:
    return {"open": str(w.open), "close": str(w.close),
            "sma5": str(cents(w.sma5)) if w.sma5 else None, "sma30": str(cents(w.sma30)) if w.sma30 else None,
            "sma30_prev": str(cents(w.sma30_prev)) if w.sma30_prev else None}
