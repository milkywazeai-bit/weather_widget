"""Runner end-to-end with a fake market (paper) and a fake Meritz HTTP layer (live)."""
from datetime import date, timedelta
from decimal import Decimal

from papas.brokers import LiveBroker, us_day_of
from papas.engine.calendar import is_trading_day, next_trading_day
from papas.engine.account import Phase
from papas.meritz import Candle, MeritzClient
from papas.runner import Runner

from test_calendar_signals_account import synthetic_path


class FakeMarket:
    def __init__(self, bars):
        self.bars = bars
        self.today = None

    def daily_candles(self, symbol, market, start, end):
        return [Candle(b.day, b.open, b.high, b.low, b.close) for b in self.bars if start <= b.day <= min(end, self.today)]


def drive(runner, market, days):
    for i, day in enumerate(days):
        market.today = day
        runner.refresh_candles(day)
        runner.morning(day)
        runner.evening(day)
        nxt = days[i + 1] if i + 1 < len(days) else day + timedelta(days=7)
        if nxt.isocalendar()[:2] != day.isocalendar()[:2]:
            runner.weekly(day)


def test_paper_runner_full_cycle(tmp_path):
    bars = synthetic_path()
    market = FakeMarket(bars)
    r = Runner(tmp_path, {}, market)
    for n in ("A", "B"):
        rt = r.ensure_account(n, "paper")
        rt.account.holdings = 1000
    drive(r, market, [b.day for b in bars])
    for n in ("A", "B"):
        acct = r.accounts[n].account
        assert acct.phase == Phase.ENDED, acct.log[-5:]
        pos = acct.position()
        assert pos["shares"] > 1000 and pos["cash"] >= 0
    # state survives a restart
    r2 = Runner(tmp_path, {}, market)
    assert r2.accounts["A"].account.position() == r.accounts["A"].account.position()
    assert (tmp_path / "events.jsonl").read_text(encoding="utf-8").count('"kind": "signal"') >= 2


def test_semi_mode_waits_for_approval(tmp_path):
    bars = synthetic_path()
    market = FakeMarket(bars)
    r = Runner(tmp_path, {"A": LiveBroker(FakeHTTP())}, market)
    rt = r.ensure_account("A", "semi")
    rt.account.holdings = 1000
    # find the week the windmill enters, then check the next morning's orders are only proposed
    days = [b.day for b in bars]
    for i, day in enumerate(days):
        market.today = day
        r.refresh_candles(day)
        out = r.morning(day)
        if out.get("A"):
            assert all(o.status == "planned" for o in out["A"])
            assert rt.awaiting == [o.id for o in out["A"]]
            r.send("A", rt.awaiting)
            assert all(o.status == "sent" for o in out["A"])
            return
        r.evening(day)
        if i + 1 < len(days) and days[i + 1].isocalendar()[:2] != day.isocalendar()[:2]:
            r.weekly(day)
    raise AssertionError("never entered")


class FakeHTTP(MeritzClient):
    """Records requests, answers like the Meritz gateway."""

    def __init__(self):
        super().__init__("k", "s", "SOXL", "AMEX", name="A")
        self.sent = []
        self.history = []

    def token(self):
        return "t"

    def _request_locked(self, method, path, *, params=None, json=None, _retry=0):
        self.sent.append((method, path, params, json))
        if path.endswith("/reserved-orders/buy") or path.endswith("/reserved-orders/sell"):
            return 200, {"rsp_cd": "5620", "rsp_msg": "ok", "data": {"oder_rsev_mst_no": str(len(self.sent)),
                                                                     "warn_cls_code": "0"}}
        if path.endswith("/orders/history"):
            return 200, {"rsp_cd": "5766", "data": self.history}
        if path.endswith("/orders/today"):
            return 200, {"rsp_cd": "5820", "data": []}
        if path.endswith("/overseas/holdings"):
            return 200, {"rsp_cd": "5766", "data": [{"ovrs_stck_symb_iscd": "SOXL", "rmnd_dqty": "1000",
                                                    "ovrs_exch_vndr_idno": "0066"}]}
        if path.endswith("/reserved-orders/cancel"):
            return 200, {"rsp_cd": "0000"}
        raise AssertionError(path)


def test_live_reservation_bodies_and_fill_sync(tmp_path):
    bars = synthetic_path()
    market = FakeMarket(bars)
    http = FakeHTTP()
    r = Runner(tmp_path, {"A": LiveBroker(http)}, market)
    rt = r.ensure_account("A", "auto")
    rt.account.holdings = 1000
    rt.account.on_week_close(date(2024, 10, 25), __import__("papas.engine.signals", fromlist=["Verdict"]).Verdict.ENTER)
    rt.start_day = date(2024, 10, 28)
    day = date(2024, 10, 28)
    market.today = day
    r.refresh_candles(day)
    r.morning(day)
    m, path, _, body = http.sent[-1]
    assert path.endswith("/reserved-orders/sell")
    assert body["rsev_aspr_tpcd"] == "7" and body["ovrs_stck_oder_prc"] == "0"
    assert body["odqt"] == "50" and body["oder_sta_date"] == "20241028" == body["oder_fin_date"]
    assert body["ovrs_exch_vndr_idno"] == "0066" and body["warn_cnfr_yn"] == "Y"
    # gateway reports the MOC fill (KST next morning 06:00 = NY close)
    http.history = [{"iscd": "SOXL.AX", "seln_byov_clcd": "1", "cntg_dqty": "50", "cntg_crnc_prc": "70.10",
                     "cntg_camt": "3505", "ovrs_stck_oder_prc": "0", "oder_date": "20241028", "oder_no": "9",
                     "cntg_no": "1", "cntg_ymdh": "2024-10-29 05:59:59", "oder_rctf_cncl_cls_code": "0"}]
    r.evening(day)
    st = rt.account.stage(1)
    assert st.sold_qty == 50 and st.proceeds == Decimal("3505")
    r.evening(day)                       # idempotent
    assert st.sold_qty == 50


def test_us_day_of_kst_timestamps():
    assert us_day_of("2026-11-25 06:00:00", date(2000, 1, 1)) == date(2026, 11, 24)     # close
    assert us_day_of("2026-11-26 09:30:00", date(2000, 1, 1)) == date(2026, 11, 25)     # after-hours
