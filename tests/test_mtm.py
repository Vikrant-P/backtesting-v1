"""Intra-trade mark-to-market (spec §12 "Mark-to-market drawdown").

Uses the base world from test_engine: a LONG entered Jan 7 09:15 (spot 103),
exiting on the Jan 8 10:00 bar's close (10:05). Marks are taken at every 5m
bar close while the position is open, except on the exit bar.
"""

from __future__ import annotations

import math
from datetime import date

from backtest_bot.costs import trade_costs
from backtest_bot.instruments import AsOf
from backtest_bot.metrics import max_drawdown, max_drawdown_pct, summarize
from conftest import Market, make_cfg, run_engine
from test_engine import (D, EXPIRY, FUT, OPT, SPOT, WEEKDAYS, base_candles, base_world,
                         drop_at, one)

START = 100000.0
DROP = {date(2020, 1, 8): drop_at(D(1, 8, 10, 0), 100.5)}


def marks(res):
    """MTM points between the seed and the exit point."""
    return res.mtm_curve[1:-1]


# --- unit -----------------------------------------------------------------------

def test_asof_carries_last_price_and_defaults_before_first_row():
    a = AsOf([D(1, 7, 9, 16), D(1, 7, 9, 18)], [10.0, 12.0], default=7.0)
    assert a.at(D(1, 7, 9, 15)) == 7.0
    assert a.at(D(1, 7, 9, 16)) == 10.0      # row stamped exactly at t counts
    assert a.at(D(1, 7, 9, 17)) == 10.0
    assert a.at(D(1, 7, 12, 0)) == 12.0


def test_max_drawdown_pct_uses_the_running_peak():
    curve = [(None, 100.0), (D(1, 1), 200.0), (D(1, 2), 150.0), (D(1, 3), 90.0),
             (D(1, 4), 300.0), (D(1, 5), 240.0)]
    assert math.isclose(max_drawdown_pct(curve), 55.0)     # 200 → 90
    assert max_drawdown_pct([(None, 100.0)]) == 0.0


# --- futures --------------------------------------------------------------------

def test_futures_marks_track_the_contract_price(market):
    # 200 at entry, 190 from Jan 7 12:00, 205 from Jan 8 09:30, exit 195 at 10:05.
    db = base_world(market, bars=DROP,
                    futures={D(1, 7, 12, 0): 190.0, D(1, 8, 9, 30): 205.0})
    res = one(run_engine(make_cfg(db, FUT)))
    r = res.rows[0]
    assert r.exit_ts == D(1, 8, 10, 5) and r.exit_prices == [195.0]

    m = dict(marks(res))
    assert m[D(1, 7, 9, 20)] == START                       # entry bar: 200 → 0
    assert m[D(1, 7, 11, 55)] == START                      # 12:00 row not yet visible
    assert m[D(1, 7, 12, 0)] == START - 500.0               # (190 - 200) × 50
    assert m[D(1, 8, 9, 25)] == START - 500.0
    assert m[D(1, 8, 9, 30)] == START + 250.0               # (205 - 200) × 50
    assert max(m) == D(1, 8, 10, 0)                         # last mark before the exit bar
    assert D(1, 8, 10, 5) not in m

    assert r.worst_open_pnl == -500.0
    costs = trade_costs([("futures", 200.0, 50, "buy"), ("futures", 195.0, 50, "sell")]).total
    assert res.mtm_curve[0] == (None, START)
    assert res.mtm_curve[-1] == (D(1, 8, 10, 5), START + r.net_pnl)

    s = summarize(res, dynamic_sizing=False)
    assert math.isclose(s.max_drawdown, 250.0 + costs)       # closed-trade curve
    # MTM: the 100,250 peak falls to the exit equity 99,750 - costs
    assert math.isclose(s.max_drawdown_mtm, 500.0 + costs)
    assert math.isclose(s.max_drawdown_mtm_pct, (500.0 + costs) / 100250.0 * 100.0)
    assert s.worst_open_pnl == -500.0


def test_mtm_drawdown_is_never_below_closed_trade_drawdown(market):
    db = base_world(market, bars=DROP)
    res = one(run_engine(make_cfg(db, FUT)))
    s = summarize(res, dynamic_sizing=False)
    assert s.max_drawdown_mtm >= s.max_drawdown
    assert max_drawdown(res.mtm_curve) == s.max_drawdown_mtm


def test_no_data_exit_drops_the_marks(market):
    db = base_world(market, bars=DROP,
                    futures={D(1, 7, 12, 0): 150.0, D(1, 8, 10, 5): None})
    res = one(run_engine(make_cfg(db, FUT)))
    r = res.rows[0]
    assert r.exit_reason == "no_data_exit" and r.worst_open_pnl is None
    assert res.mtm_curve == [(None, START)]
    s = summarize(res, dynamic_sizing=False)
    assert (s.max_drawdown_mtm, s.max_drawdown_mtm_pct, s.worst_open_pnl) == (0.0, 0.0, None)


# --- options --------------------------------------------------------------------

def test_options_marks_value_both_legs(market):
    m = market
    base_candles(m)
    for day in WEEKDAYS[2:]:
        m.bars(day, DROP.get(day, 104.0))
    m.expiry("options", date(2019, 12, 26)).expiry("options", date(2020, 1, 16))
    m.expiry("options", EXPIRY)
    jan16 = date(2020, 1, 16)
    m.ladder(D(1, 7, 9, 16), jan16, "PUT", {95.0: 1.0, 100.0: 3.0, 105.0: 6.0, 110.0: 9.0})
    m.option(D(1, 7, 12, 0), jan16, "PUT", 105.0, 10.0)     # short leg up
    m.option(D(1, 7, 12, 0), jan16, "PUT", 100.0, 5.0)
    m.option(D(1, 7, 13, 0), jan16, "PUT", 100.0, 6.0)      # hedge only
    m.option(D(1, 7, 13, 0), jan16, "PUT", 110.0, 99.0)     # not held: ignored
    m.ladder(D(1, 8, 10, 5), jan16, "PUT", {95.0: 2.0, 100.0: 4.0, 105.0: 8.0, 110.0: 11.0})
    db = m.close()

    res = one(run_engine(make_cfg(db, OPT)))
    r = res.rows[0]
    assert [leg.strike for leg in r.fill.legs] == [105.0, 100.0]
    pts = dict(marks(res))
    assert pts[D(1, 7, 11, 55)] == START                            # (6-3)-(6-3)
    assert pts[D(1, 7, 12, 0)] == START + ((6 - 3) - (10 - 5)) * 50  # -100
    assert pts[D(1, 7, 13, 0)] == START + ((6 - 3) - (10 - 6)) * 50  # -50
    assert pts[D(1, 8, 10, 0)] == START - 50.0
    assert r.worst_open_pnl == -100.0


def test_debit_marks_value_both_legs_by_side(market):
    """Bull call spread: ATM 105 CALL bought at 4, 110 CALL sold at 2."""
    m = market
    base_candles(m)
    for day in WEEKDAYS[2:]:
        m.bars(day, DROP.get(day, 104.0))
    m.expiry("options", date(2019, 12, 26)).expiry("options", date(2020, 1, 16))
    m.expiry("options", EXPIRY)
    jan16 = date(2020, 1, 16)
    m.ladder(D(1, 7, 9, 16), jan16, "CALL", {100.0: 7.0, 105.0: 4.0, 110.0: 2.0})
    m.option(D(1, 7, 12, 0), jan16, "CALL", 105.0, 6.0)     # bought leg up: +2
    m.option(D(1, 7, 13, 0), jan16, "CALL", 110.0, 3.5)     # sold leg up: -1.5
    m.ladder(D(1, 8, 10, 5), jan16, "CALL", {100.0: 5.0, 105.0: 3.0, 110.0: 1.5})
    db = m.close()

    res = one(run_engine(make_cfg(db, OPT, {"spread_type": "debit"})))
    r = res.rows[0]
    assert [(leg.strike, leg.side) for leg in r.fill.legs] == [(105.0, "buy"), (110.0, "sell")]
    pts = dict(marks(res))
    assert pts[D(1, 7, 11, 55)] == START
    assert pts[D(1, 7, 12, 0)] == START + (6 - 4) * 50                   # +100
    assert pts[D(1, 7, 13, 0)] == START + ((6 - 4) + (2 - 3.5)) * 50     # +25
    assert r.worst_open_pnl == 0.0


def test_long_option_marks_follow_the_bought_option(market):
    """LONG buys the ATM 105 CALL at 4; nothing is sold against it."""
    m = market
    base_candles(m)
    for day in WEEKDAYS[2:]:
        m.bars(day, DROP.get(day, 104.0))
    m.expiry("options", date(2019, 12, 26)).expiry("options", date(2020, 1, 16))
    m.expiry("options", EXPIRY)
    jan16 = date(2020, 1, 16)
    m.ladder(D(1, 7, 9, 16), jan16, "CALL", {100.0: 7.0, 105.0: 4.0, 110.0: 2.0})
    m.option(D(1, 7, 12, 0), jan16, "CALL", 105.0, 6.0)     # up 2
    m.option(D(1, 7, 13, 0), jan16, "CALL", 110.0, 3.5)     # another strike: ignored
    m.option(D(1, 7, 14, 0), jan16, "CALL", 105.0, 1.5)     # down 2.5
    m.ladder(D(1, 8, 10, 5), jan16, "CALL", {100.0: 5.0, 105.0: 3.0, 110.0: 1.5})
    db = m.close()

    res = one(run_engine(make_cfg(db, OPT, {"spread_type": "long_option"})))
    r = res.rows[0]
    pts = dict(marks(res))
    assert pts[D(1, 7, 11, 55)] == START
    assert pts[D(1, 7, 12, 0)] == START + (6 - 4) * 50                   # +100
    assert pts[D(1, 7, 13, 0)] == START + (6 - 4) * 50                   # unchanged
    assert pts[D(1, 7, 14, 0)] == START + (1.5 - 4) * 50                 # -125
    assert r.worst_open_pnl == -125.0


# --- spot -----------------------------------------------------------------------

def test_spot_marks_use_the_bar_close(market):
    db = base_world(market, bars=DROP, kind="spot")
    res = one(run_engine(make_cfg(db, SPOT)))
    r = res.rows[0]
    assert {v for _, v in marks(res)} == {START + (104.0 - 103.0) * 10}
    assert r.worst_open_pnl == 10.0
    s = summarize(res, dynamic_sizing=False)
    assert math.isclose(s.max_drawdown_mtm, 10.0 - r.net_pnl)       # 100,010 → exit
    assert math.isclose(s.max_drawdown, -r.net_pnl)


def test_spot_open_at_end_adds_no_marks(market):
    db = base_world(market, kind="spot")
    res = one(run_engine(make_cfg(db, SPOT)))
    assert res.open_at_end == 1 and res.mtm_curve == [(None, START)]


def test_marks_do_not_change_trades(tmp_path):
    """Marks are reporting only: an extreme intra-trade price changes nothing else."""
    calm = base_world(Market(tmp_path / "calm.duckdb"), bars=DROP)
    wild = base_world(Market(tmp_path / "wild.duckdb"), bars=DROP,
                      futures={D(1, 7, 12, 0): 10.0, D(1, 8, 9, 0): 900.0})
    a = one(run_engine(make_cfg(calm, FUT))).rows
    b = one(run_engine(make_cfg(wild, FUT))).rows
    assert a[0].worst_open_pnl == 0.0 and b[0].worst_open_pnl == (10.0 - 200.0) * 50
    for r in a + b:
        r.worst_open_pnl = None
    assert a == b
