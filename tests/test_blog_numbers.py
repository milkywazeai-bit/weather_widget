"""Reproduce the author's live-trading sheets (posts 278/280/281/285/286) and examples (256/284)."""
from datetime import date
from decimal import Decimal

import pytest

from papas.engine.calendar import trading_days_from
from papas.engine.ladder import interval_for, ladder_prices
from papas.engine.money import D, cents
from papas.engine.stage import Stage, StageStatus


def make_stage(no, sells, qty=80, interval=None):
    days = trading_days_from(date(2026, 10, 19), 5)
    st = Stage(no, qty * len(sells), interval or interval_for(no), days)
    for d, px in zip(days, sells):
        st.record_sell(d, qty, px)
    assert st.sells_complete()
    st.build_ladder()
    return st


def prices(st):
    return [str(s.price) for s in st.slots]


def test_interval_schedule():
    assert [str(interval_for(n)) for n in range(1, 8)] == ["0.05", "0.045", "0.04", "0.035", "0.03", "0.025", "0.025"]
    assert interval_for(1, late_entry=True) == D("0.025")


def test_stage1_sheet():
    st = make_stage(1, [98.65, 97.55, 103.24, 82.11, 83.56])
    assert st.sold_qty == 400 and cents(st.proceeds) == D("37208.80")
    assert cents(st.avg_sell) == D("93.02")
    assert prices(st) == ["88.37", "83.95", "79.75", "75.77", "71.98"]   # 75.77 needs unrounded avg
    assert [s.qty for s in st.slots] == [80] * 5
    assert round(st.coverage * 100, 2) == D("77.38")
    for i, px in enumerate([85.79, 82.32, 79.75, 75.77, 71.98], start=1):
        st.record_buy(date(2026, 10, 30), 80, px, "ladder", i)
    assert st.status == StageStatus.DONE
    profits = [round(st.slot_profit(f)) for f in st.fills if f.kind == "ladder"]
    assert profits == [579, 856, 1062, 1380, 1683]
    assert round(st.realized_profit) == 5560


@pytest.mark.parametrize("no,sells,expected", [
    (2, [90.50, 101.08, 107.35, 102.39, 77.05], ["91.37", "87.26", "83.33", "79.58", "76.00"]),
    (3, [68.17, 73.12, 66.68, 40.87, 45.97], ["56.60", "54.34", "52.17", "50.08", "48.08"]),
    (4, [73.12, 66.68, 40.87, 45.97, 56.20], ["54.59", "52.68", "50.83", "49.05", "47.34"]),
    (5, [56.06, 66.03, 65.53, 58.32, 48.76], ["57.17", "55.46", "53.79", "52.18", "50.61"]),
    (6, [49.07, 49.26, 45.30, 30.88, 43.21], ["42.46", "41.39", "40.36", "39.35", "38.37"]),
])
def test_live_stage_ladders(no, sells, expected):
    assert prices(make_stage(no, sells)) == expected


def test_comic_example():
    st = make_stage(1, [52, 51, 50, 49, 48], qty=20)
    assert st.avg_sell == 50
    assert prices(st) == ["47.50", "45.13", "42.87", "40.73", "38.69"]
    cost = sum(s.price * s.qty for s in st.slots)
    assert cost == D("4298.40") and st.proceeds - cost == D("701.60")


def test_original_post_256_10pct_rule():
    assert [str(p) for p in ladder_prices(D(100), D("0.10"))] == ["90.00", "81.00", "72.90", "65.61", "59.05"]


def test_makeup50_and_100_amounts_post_256():
    days = trading_days_from(date(2025, 3, 31), 5)
    st = Stage(1, 50, D("0.10"), days)
    for d in days:
        st.record_sell(d, 10, 100)          # 5,000 proceeds, avg 100
    st.build_ladder()
    st.record_buy(days[-1], 10, 90, "ladder", 1)
    st.record_buy(days[-1], 10, 81, "ladder", 2)   # 1,710 spent
    assert st.makeup50_amount() == D("790")
    assert st.makeup50_amount() / 5 == D("158")
    st.record_buy(days[-1], 1, 790, "makeup50")    # top-up to 2,500 (price irrelevant here)
    st.record_buy(days[-1], 10, D("65.61"), "ladder", 4)
    st.record_buy(days[-1], 10, D("59.05"), "ladder", 5)
    assert st.cash_left == D("1253.40")
    assert st.makeup100_amount() / 5 == D("250.68")


def test_cash_cap_trims_deepest_slots():
    days = trading_days_from(date(2025, 3, 31), 5)
    st = Stage(1, 100, D("0.05"), days)
    for d in days:
        st.record_sell(d, 20, 50)
    st.build_ladder()
    st.record_buy(days[-1], 20, D("47.50"), "ladder", 1)
    st.record_buy(days[-1], 60, D("49"), "makeup50")        # big top-up eats the cash
    changes = st.cap_ladder_to_cash()
    assert changes and changes[0][0] == 5
    open_cost = sum(s.price * s.open_qty for s in st.open_ladder)
    assert open_cost <= st.cash_left
