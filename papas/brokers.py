"""Brokers turn OrderIntents into orders and report executions.

LiveBroker  — 메리츠 예약주문 API
PaperBroker — 실제 일봉으로 체결을 가정 (모의 모드, 실주문 없음)
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

from .engine.money import D
from .meritz import (ASPR_LIMIT, ASPR_LOC, ASPR_MOC, RSEV_NORMAL, RSEV_PERIOD_REMAIN, Candle, MeritzClient,
                     Reserve)

KST = ZoneInfo("Asia/Seoul")
NY = ZoneInfo("America/New_York")
LADDER_DAYS = 30          # 기간잔량 예약 기간(달력일). 끝나면 남은 수량으로 다시 건다.


@dataclass
class Order:
    """주문장부 1줄. 엔진 intent 와 실제 주문(예약)을 잇는다."""
    id: int
    day: date                 # 주문이 나가는 미국 거래일
    kind: str                 # sell_moc | buy_loc | buy_limit_gtc | buy_limit_fast
    stage: int
    qty: int
    limit: Decimal | None
    slot: int | None
    purpose: str
    status: str = "planned"   # planned | sent | failed | unknown | cancelled | expired | skipped
    end: date | None = None
    ref_date: str | None = None
    ref_no: str | None = None
    msg: str = ""
    filled: int = 0

    def to_dict(self) -> dict:
        return {k: (str(v) if isinstance(v, Decimal) else v.isoformat() if isinstance(v, date) else v)
                for k, v in self.__dict__.items()}

    @staticmethod
    def from_dict(d: dict) -> "Order":
        o = Order(**{**d, "day": date.fromisoformat(d["day"]),
                     "limit": Decimal(d["limit"]) if d.get("limit") is not None else None,
                     "end": date.fromisoformat(d["end"]) if d.get("end") else None})
        return o


@dataclass
class Exec:
    key: str
    day: date                 # 미국 거래일
    side: str
    order_price: Decimal
    qty: int
    price: Decimal


def us_day_of(kst_ts: str, fallback: date) -> date:
    try:
        t = datetime.strptime(kst_ts[:19], "%Y-%m-%d %H:%M:%S").replace(tzinfo=KST)
        return t.astimezone(NY).date()
    except Exception:
        return fallback


class LiveBroker:
    paper = False

    def __init__(self, client: MeritzClient):
        self.c = client

    def place(self, o: Order) -> None:
        if o.kind == "sell_moc":
            r = Reserve("SELL", ASPR_MOC, o.qty, D(0), RSEV_NORMAL, o.day, o.day)
        elif o.kind == "buy_loc":
            r = Reserve("BUY", ASPR_LOC, o.qty, o.limit, RSEV_NORMAL, o.day, o.day)
        elif o.kind == "buy_limit_fast":
            r = Reserve("BUY", ASPR_LIMIT, o.qty, o.limit, RSEV_NORMAL, o.day, o.day)
        elif o.kind == "buy_limit_gtc":
            o.end = o.end or o.day + timedelta(days=LADDER_DAYS)
            r = Reserve("BUY", ASPR_LIMIT, o.qty, o.limit, RSEV_PERIOD_REMAIN, o.day, o.end)
        else:
            raise ValueError(o.kind)
        res = self.c.reserve(r)
        o.status = "sent" if res.ok else ("unknown" if res.unknown else "failed")
        o.ref_no, o.ref_date, o.msg = res.no, res.date or o.day.strftime("%Y%m%d"), res.message

    def cancel(self, o: Order) -> bool:
        """예약 취소 + 그날 이미 발주된 같은 가격 미체결 주문도 취소."""
        ok = True
        if o.ref_no:
            ok = self.c.cancel_reservation(o.ref_date, o.ref_no).ok
        if o.limit is not None:
            for row in self.c.open_orders_today():
                if D(row.get("ovrs_stck_oder_prc")) == D(o.limit):
                    ok = self.c.cancel_order(row).ok and ok
        if ok:
            o.status = "cancelled"
        return ok

    def executions(self, start: date, end: date, _book=None) -> list[Exec]:
        out = []
        for e in self.c.executions(start - timedelta(days=1), end + timedelta(days=1)):
            out.append(Exec(e.key, us_day_of(e.filled_at, end), e.side, e.order_price, int(e.qty), e.price))
        return out

    def holdings(self) -> int:
        return int(self.c.holding_qty())


@dataclass
class PaperBroker:
    """모의: 주문은 장부에만, 체결은 그날 일봉으로 가정."""
    candles: dict[date, Candle] = field(default_factory=dict)
    paper_holdings: int = 0
    paper = True

    def place(self, o: Order) -> None:
        if o.kind == "buy_limit_gtc":
            o.end = o.end or o.day + timedelta(days=LADDER_DAYS)
        o.status, o.ref_no, o.msg = "sent", f"P{o.id}", "모의"

    def cancel(self, o: Order) -> bool:
        o.status = "cancelled"
        return True

    def executions(self, start: date, end: date, book: list[Order] = ()) -> list[Exec]:
        out = []
        for day in sorted(d for d in self.candles if start <= d <= end):
            bar = self.candles[day]
            for o in book:
                if o.status != "sent" or o.filled >= o.qty:
                    continue
                key = f"P{o.id}-{day.isoformat()}"
                left = o.qty - o.filled
                if o.kind == "sell_moc" and o.day == day:
                    out.append(Exec(key, day, "SELL", D(0), left, bar.close))
                elif o.kind == "buy_loc" and o.day == day and bar.close <= o.limit:
                    out.append(Exec(key, day, "BUY", o.limit, left, bar.close))
                elif o.kind == "buy_limit_fast" and o.day == day and bar.low <= o.limit:
                    out.append(Exec(key, day, "BUY", o.limit, left, min(bar.open, o.limit)))
                elif (o.kind == "buy_limit_gtc" and o.day <= day <= (o.end or day)
                      and bar.low <= o.limit):
                    out.append(Exec(key, day, "BUY", o.limit, left, min(bar.open, o.limit)))
        return out

    def holdings(self) -> int:
        return self.paper_holdings
