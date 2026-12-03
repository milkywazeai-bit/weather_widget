from datetime import date, timedelta
from decimal import Decimal

from papas.engine.account import Account, Phase
from papas.engine.calendar import is_trading_day, next_trading_day, nyse_holidays, trading_days_from
from papas.engine.money import D
from papas.engine.paper import replay
from papas.engine.signals import Bar, Verdict, WeekBar, combine, judge, to_weekly
from papas.engine.stage import StageStatus


# ---------------------------------------------------------------- calendar
def test_2026_holidays():
    h = nyse_holidays(2026)
    for d in [date(2026, 1, 1), date(2026, 1, 19), date(2026, 2, 16), date(2026, 4, 3), date(2026, 5, 25),
              date(2026, 6, 19), date(2026, 7, 3), date(2026, 9, 7), date(2026, 11, 26), date(2026, 12, 25)]:
        assert d in h, d


def test_stage8_sell_window_skips_thanksgiving():
    # Post 286: stage 8 sells 11.25 ~ 12.02, "Working Day 로 5일"
    assert trading_days_from(date(2026, 11, 25), 5) == [
        date(2026, 11, 25), date(2026, 11, 27), date(2026, 11, 30), date(2026, 12, 1), date(2026, 12, 2)]


# ---------------------------------------------------------------- signals
def wb(o, c, sma5, sma30, sma30_prev=None):
    return WeekBar(date(2026, 1, 9), D(o), D(max(o, c)), D(min(o, c)), D(c), D(sma5), D(sma30),
                   D(sma30_prev if sma30_prev is not None else sma30))


def test_judge():
    assert judge(wb(95, 90, 100, 100), active=False) == Verdict.ENTER        # bearish, body below 30
    assert judge(wb(90, 95, 100, 100), active=False) == Verdict.NONE         # bullish candle: no entry
    assert judge(wb(99, 101, 100, 100), active=False) == Verdict.NONE        # body crosses 30
    assert judge(wb(60, 55, 62.8, 100), active=True) == Verdict.RUN
    assert judge(wb(64, 66, 62.8, 100), active=True) == Verdict.PAUSE
    assert judge(wb(61, 64, 62.8, 100), active=True) == Verdict.HOLD         # straddles 5-week line
    assert judge(wb(101, 105, 95, 100, 99), active=True) == Verdict.EXIT     # above rising 30
    assert judge(wb(101, 105, 95, 100, 101), active=True) == Verdict.PAUSE   # 30 still falling: no exit


def test_combine_policies():
    soxx, soxl = wb(95, 90, 100, 100), wb(105, 104, 100, 100)
    assert combine(soxx, soxl, False, "soxx").verdict == Verdict.ENTER
    c = combine(soxx, soxl, False, "both")
    assert c.verdict == Verdict.NONE and c.disagree


def test_to_weekly_sma():
    daily, d = [], date(2025, 1, 6)
    for i in range(40 * 7):
        day = d + timedelta(days=i)
        if is_trading_day(day):
            daily.append(Bar(day, D(100), D(101), D(99), D(100)))
    weeks = to_weekly(daily)
    assert weeks[29].sma30 == 100 and weeks[3].sma5 is None and weeks[4].sma5 == 100
    assert all(w.day.weekday() <= 4 for w in weeks)


# ---------------------------------------------------------------- account
def test_entry_schedules_two_lots_a_week_apart():
    a = Account("A", holdings=1600)
    a.on_week_close(date(2026, 10, 16), Verdict.ENTER)
    assert a.phase == Phase.RUNNING
    assert a.pending_starts == [(date(2026, 10, 19), 400), (date(2026, 10, 26), 400)]


def test_same_day_start_is_staggered_3_days():
    # Post 280: stage 7 would start with stage 6 on 11.17 -> moved to 11.20
    a = Account("A", holdings=1600, phase=Phase.RUNNING)
    a.pending_starts = [(date(2026, 11, 17), 400)]
    assert a._schedule_start(date(2026, 11, 17), 400) == date(2026, 11, 20)


def test_full_cycle_daily_intents():
    a = Account("A", holdings=1600)
    a.on_week_close(date(2026, 10, 16), Verdict.ENTER)
    day, prev = date(2026, 10, 19), D(100)
    sells = []
    for _ in range(5):
        for it in a.plan_day(day, prev):
            assert it.kind == "sell_moc" and it.qty == 80
            a.stage(it.stage).record_sell(day, it.qty, 90)
            sells.append(it)
        ladder = a.after_close(day, 90)
        day = next_trading_day(day)
    assert len(sells) == 5
    st = a.stage(1)
    assert st.status == StageStatus.BUYING
    assert [o.kind for o in ladder] == ["buy_limit_gtc"] * 5
    assert [str(o.limit) for o in ladder] == ["85.50", "81.23", "77.16", "73.31", "69.64"]


# ---------------------------------------------------------------- replay
def synthetic_path():
    """Up 40 weeks, crash 45%, base, then recover above the old line."""
    prices, p = [], 60.0
    for w in range(40):
        p *= 1.01
        prices.append(p)
    for w in range(12):
        p *= 0.95
        prices.append(p)
    for w in range(8):
        p *= 1.0 if w % 2 else 0.99
        prices.append(p)
    for w in range(40):
        p *= 1.03
        prices.append(p)
    daily, d = [], date(2024, 1, 1)
    for wp in prices:
        week = [d + timedelta(days=i) for i in range(5)]
        for i, day in enumerate(week):
            if not is_trading_day(day):
                continue
            o = wp * (1 + 0.004 * ((i % 3) - 1))
            c = wp * (1 - 0.003 * ((i % 2) * 2 - 1)) if i < 4 else wp * 0.995
            daily.append(Bar(day, D(round(o, 2)), D(round(max(o, c) * 1.01, 2)),
                             D(round(min(o, c) * 0.99, 2)), D(round(c, 2))))
        d += timedelta(days=7)
    return daily


def test_replay_runs_a_whole_cycle():
    daily = synthetic_path()
    weeks = to_weekly(daily)
    acct = Account("A", holdings=1000)
    runner = replay(acct, daily, weeks, weeks)
    assert acct.stages, acct.log
    assert acct.phase == Phase.ENDED, acct.log[-5:]
    pos = acct.position()
    assert pos["cash"] >= 0
    assert pos["shares"] > 1000          # windmill should add shares in a falling market
    assert all(s.cash_left >= 0 for s in acct.stages)


def test_missed_sell_day_extends_window():
    a = Account("A", holdings=1600)
    a.on_week_close(date(2026, 10, 16), Verdict.ENTER)
    d1 = date(2026, 10, 19)
    a.plan_day(d1, 100)                  # order planned but never filled (e.g. not approved)
    a.after_close(d1, 99)
    st = a.stage(1)
    assert st.sell_days[0] == date(2026, 10, 20) and st.sell_days[-1] == date(2026, 10, 26)
    assert len(st.sell_days) == 5


def test_state_roundtrip(tmp_path):
    from papas.engine.store import account_from_dict, account_to_dict, load_json, save_json
    daily = synthetic_path()
    weeks = to_weekly(daily)
    acct = Account("A", holdings=1000)
    replay(acct, daily[:300], weeks, weeks)
    save_json(tmp_path / "s.json", account_to_dict(acct))
    back = account_from_dict(load_json(tmp_path / "s.json"))
    assert account_to_dict(back) == account_to_dict(acct)
    assert back.position() == acct.position()
