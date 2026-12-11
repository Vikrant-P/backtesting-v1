"""Ratcheting close-based stops (all of them, plus `ratchet_low`) and the momentum filter.

Engine scenarios reuse the test_exit_rules base world (a LONG entered Jan 7 09:15,
sma 2, 4h candles, spot) and its mirror, so each rule is checked in both directions.
"""

from __future__ import annotations

import numpy as np
import pytest

from backtest_bot.config import ConfigError, expand_grid, parse_config
from backtest_bot.data import Candles
from backtest_bot.signals import (LONG, SHORT, detect_crosses, detect_states,
                                  momentum_masks)
from conftest import make_cfg, run_engine
from test_engine import SPOT, D
from test_exit_rules import MIRROR, cfg_for, world


# --- ratchet_low and the ratchet on every close-based rule --------------------------

def run_one(market, rule, overrides, mirror, **params):
    db = world(market, mirror, overrides)
    res = run_engine(cfg_for(db, rule, long_sma_filter_period=3, **params))
    assert len(res) == 1 and len(res[0].rows) == 1
    return res[0].rows[0]


@pytest.mark.parametrize("mirror", [False, True], ids=["long", "short"])
def test_ratchet_low_exits_on_a_close_below_the_highest_low(market, mirror):
    # Candle lows: Jan 7 09:15 low 100 (entry candle, the first stop), 13:15 low 104
    # (the stop moves up), Jan 8 09:15 closes 103 < 104 -> exit at the next candle's open.
    ov = {D(1, 7, 9, 15): (103, 108, 100, 106), D(1, 7, 13, 15): (106, 110, 104, 108),
          D(1, 8, 9, 15): (108, 109, 101, 103)}
    r = run_one(market, "ratchet_low", ov, mirror)
    assert (r.exit_ts, r.exit_reason) == (D(1, 8, 13, 15), "low_stop")
    assert r.final_trailing_stop == (MIRROR - 104.0 if mirror else 104.0)


@pytest.mark.parametrize("mirror", [False, True], ids=["long", "short"])
def test_ratchet_low_ignores_a_wick_below_the_stop(market, mirror):
    # Jan 7 13:15 wicks to 90 but closes 108: the stop stays at 100 (never drops to 90)
    # and the trade survives; Jan 8 09:15 then closes 99 < 100 and exits.
    ov = {D(1, 7, 9, 15): (103, 108, 100, 106), D(1, 7, 13, 15): (106, 110, 90, 108),
          D(1, 8, 9, 15): (108, 109, 95, 99)}
    r = run_one(market, "ratchet_low", ov, mirror)
    assert (r.exit_ts, r.exit_reason) == (D(1, 8, 13, 15), "low_stop")
    assert r.final_trailing_stop == (MIRROR - 100.0 if mirror else 100.0)


@pytest.mark.parametrize("mirror", [False, True], ids=["long", "short"])
def test_prev_open_stop_does_not_loosen(market, mirror):
    # Levels (the previous candle's open): 102 (entry candle), 108 (Jan 7 13:15),
    # then 104 (Jan 8 09:15), which must NOT loosen the stop. Jan 8 09:15 closes 106:
    # fine against 104, below the kept 108 -> exit at Jan 8 13:15. The per-candle rule
    # would exit a candle later (Jan 8 13:15 closes 106 < 109, filled Jan 9 09:15).
    ov = {D(1, 7, 9, 15): (108, 110, 103, 107), D(1, 7, 13, 15): (104, 111, 103, 109),
          D(1, 8, 9, 15): (109, 110, 104, 106)}
    r = run_one(market, "close_below_prev_open", ov, mirror)
    assert (r.exit_ts, r.exit_reason) == (D(1, 8, 13, 15), "close_lt_prev_open")
    assert r.final_trailing_stop == (MIRROR - 108.0 if mirror else 108.0)


@pytest.mark.parametrize("mirror", [False, True], ids=["long", "short"])
def test_prev_close_stop_is_the_best_close_since_entry(market, mirror):
    # Open < previous close, ratcheted: the stop reaches 112 (Jan 7 09:15's close).
    # Jan 8 09:15 opens 108 < 112 -> exit at Jan 8 13:15. The per-candle rule compares
    # with 106 (Jan 7 13:15's close), does not fire there, and only fires a candle later.
    ov = {D(1, 7, 9, 15): (103, 113, 102, 112), D(1, 7, 13, 15): (112, 113, 104, 106),
          D(1, 8, 9, 15): (108, 109, 105, 107)}
    r = run_one(market, "open_below_prev_close", ov, mirror)
    assert (r.exit_ts, r.exit_reason) == (D(1, 8, 13, 15), "open_lt_prev_close")
    assert r.final_trailing_stop == (MIRROR - 112.0 if mirror else 112.0)


# --- the momentum filter ----------------------------------------------------------

def candles(closes, highs=None, lows=None) -> Candles:
    from datetime import datetime, timedelta
    c = np.array(closes, dtype=float)
    ts = [datetime(2020, 1, 1, 9, 15) + timedelta(days=k) for k in range(len(c))]
    return Candles(ts, c.copy(), np.array(highs if highs is not None else c + 1, dtype=float),
                   np.array(lows if lows is not None else c - 1, dtype=float), c)


UP_DOWN = [1, 2, 3, 2, 3, 4, 5]


def test_strict_closes_masks():
    rising, falling = momentum_masks(candles(UP_DOWN), 3, "strict_closes")
    assert rising.tolist() == [False, False, True, False, False, True, True]
    assert not falling.any()
    # the mirror series is falling at the same candles
    _, falling = momentum_masks(candles([-x for x in UP_DOWN]), 3, "strict_closes")
    assert falling.tolist() == rising.tolist()


def test_two_points_is_one_step():
    rising, _ = momentum_masks(candles(UP_DOWN), 2, "strict_closes")
    assert rising.tolist() == [False, True, True, False, True, True, True]


def test_net_closes_compares_only_the_ends():
    rising, falling = momentum_masks(candles(UP_DOWN), 3, "net_closes")
    # close[i] > close[i-2]: 3>1, 2>2 no, 3>3 no, 4>2, 5>3
    assert rising.tolist() == [False, False, True, False, False, True, True]
    # [1, 3, 2]: not strictly rising, but 2 > 1 over the ends
    r_strict, _ = momentum_masks(candles([1, 3, 2]), 3, "strict_closes")
    r_net, _ = momentum_masks(candles([1, 3, 2]), 3, "net_closes")
    assert not r_strict[2] and r_net[2]
    _, f_net = momentum_masks(candles([3, 1, 2]), 3, "net_closes")
    assert f_net[2]


def test_highs_lows_needs_both_series():
    closes = [1, 2, 3, 4]
    both_up = momentum_masks(candles(closes), 3, "highs_lows")[0]
    assert both_up.tolist() == [False, False, True, True]
    # the last low dips below the one before: higher highs but not higher lows
    r, _ = momentum_masks(candles(closes, lows=[0, 1, 2, 1.5]), 3, "highs_lows")
    assert r.tolist() == [False, False, True, False]
    # lower highs and lower lows is falling
    _, f = momentum_masks(candles([4, 3, 2]), 3, "highs_lows")
    assert f.tolist() == [False, False, True]


def test_not_enough_points_is_false_and_ten_points_work():
    rising, _ = momentum_masks(candles(list(range(12))), 10, "strict_closes")
    assert rising.tolist() == [False] * 9 + [True] * 3
    r, f = momentum_masks(candles([1.0]), 3, "net_closes")
    assert not r.any() and not f.any()


def test_masks_filter_both_detectors_per_direction():
    close = np.array([9.0, 11.0, 9.0, 9.0])     # the last candle never signals
    line = np.full(4, 10.0)
    rising = np.zeros(4, dtype=bool)
    falling = np.array([False, False, True, False])
    dirs = lambda xs: [c.direction for c in xs]
    assert dirs(detect_crosses(close, line, line)) == [LONG, SHORT]
    assert dirs(detect_crosses(close, line, line, rising, falling)) == [SHORT]
    assert dirs(detect_crosses(close, line, line, rising, rising)) == []
    assert dirs(detect_states(close, line, line)) == [SHORT, LONG, SHORT]
    assert dirs(detect_states(close, line, line, rising, falling)) == [SHORT]
    assert dirs(detect_states(close, line, line, ~rising, rising)) == [LONG]


def test_failed_cross_does_not_change_the_reset_state():
    """After an exit the book needs an arming candle; a cross that fails the filter is
    skipped without arming or disarming anything, and the next valid cross enters."""
    from backtest_bot.indicators import Indicators
    from backtest_bot.signals import SignalBook
    closes = [8, 9, 11, 12, 9, 9.5, 9, 11, 8, 9, 11, 12]   # crosses at 2, 7 (9.5>9: fails), 10
    c = candles(closes)
    line = np.full(len(closes), 10.0)
    ind = Indicators(line, None, np.ones(len(closes)), line, line)
    start = c.ts[0]

    def entries(momentum):
        book = SignalBook(c, ind, 0, start, "strict_reset", True, False, "cross", momentum)
        first = book.next_signal()
        book.on_exit(LONG, c.ts[3])   # the arming candle is index 4 (close 9 < 10)
        return first.crossover_index, book.next_signal().crossover_index

    assert entries(None) == (2, 7)
    assert entries((3, "strict_closes")) == (2, 10)


# --- engine, config and report ----------------------------------------------------

def test_engine_momentum_filter_skips_the_cross(market):
    """The base world's cross candle (Jan 6 13:15 closes 102) follows closes 97 and 99:
    two closes rise only over its last step. Strict 3 points fails it, net 3 and
    strict 2 pass."""
    db = world(market, False)
    res = run_engine(cfg_for(db, "ratchet_close", enable_short_positions=False,
                             use_momentum_filter=[False, True],
                             momentum_points=[2, 3],
                             momentum_method=["strict_closes", "net_closes"]))
    by = {(r.cell.params.use_momentum_filter, r.cell.params.momentum_points,
           r.cell.params.momentum_method): r for r in res}
    assert set(by) == {(False, None, None),
                       (True, 2, "strict_closes"), (True, 2, "net_closes"),
                       (True, 3, "strict_closes"), (True, 3, "net_closes")}
    traded = {k: (len(r.rows) + r.open_at_end) > 0 for k, r in by.items()}
    assert traded == {(False, None, None): True,
                      (True, 2, "strict_closes"): True, (True, 2, "net_closes"): True,
                      (True, 3, "strict_closes"): False, (True, 3, "net_closes"): True}
    off = by[(False, None, None)]
    on = by[(True, 3, "net_closes")]
    assert [(r.entry_ts, r.exit_ts) for r in on.rows] == [(r.entry_ts, r.exit_ts)
                                                          for r in off.rows]


def test_momentum_config_defaults_ids_and_limits(market):
    from backtest_bot.config import Params
    from test_exit_rules import base_params
    p = Params(**base_params())
    assert not p.use_momentum_filter and "mom" not in p.combo_id   # ids unchanged
    p = Params(**base_params(use_momentum_filter=True, momentum_points=3,
                             momentum_method="net_closes"))
    assert p.combo_id.endswith("_entrycross_mom3nc_bothdir")
    base = make_cfg("x.duckdb", SPOT)
    for bad in (dict(momentum_points=1), dict(momentum_points=11),
                dict(momentum_method="wicks"), dict(use_momentum_filter="yes")):
        cfg = make_cfg("x.duckdb", SPOT, parameters=bad)
        with pytest.raises(ConfigError):
            parse_config(cfg)
    assert len(expand_grid(parse_config(base))) == 1


def test_momentum_columns_in_run_config():
    from backtest_bot.report import RUN_CONFIG_COLUMNS
    for k in ("use_momentum_filter", "momentum_points", "momentum_method"):
        assert k in RUN_CONFIG_COLUMNS


def test_ratchet_low_tag_and_sweep(market):
    from backtest_bot.config import Params
    from test_exit_rules import base_params
    p = Params(**base_params(exit_rule="ratchet_low"))
    assert "_xrls_" in p.combo_id and "atr" not in p.combo_id
