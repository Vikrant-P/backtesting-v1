"""exit_rule, ma_type and entry_mode (spec §3 "Entry mode", §4 "Exit rules").

Every engine scenario is the test_engine base world (sma 2, 4h candles) on a spot
instrument, run twice: as is (a LONG entered Jan 7 09:15) and mirrored around 200
(the same trade as a SHORT), so each rule is checked in both directions.

Base candles (open = close unless overridden), indices 0..:
  Jan 2 13:15 100 | Jan 3 09:15 101, 13:15 99 | Jan 6 09:15 97, 13:15 102 (cross)
  Jan 7 09:15 103 (entry candle), 13:15 106 | every later candle 106
5m bars are 104 everywhere (mirrored: 96).
"""

from __future__ import annotations

from datetime import date, datetime, time

import numpy as np
import pytest
import talib

from backtest_bot.config import Params, expand_grid, parse_config
from backtest_bot.data import Candles
from backtest_bot.indicators import compute_indicators
from backtest_bot.signals import LONG, SHORT, Cross, detect_states
from conftest import make_cfg, run_engine
from test_engine import SPOT, WEEKDAYS, D

MIRROR = 200.0


def world(market, mirror: bool, overrides: dict | None = None, bars=None) -> str:
    """The base world; `overrides` maps a candle ts to (o, h, l, c) in LONG terms."""
    m = (lambda x: MIRROR - x) if mirror else (lambda x: x)
    closes = {D(1, 2, 13, 15): 100, D(1, 3, 9, 15): 101, D(1, 3, 13, 15): 99,
              D(1, 6, 9, 15): 97, D(1, 6, 13, 15): 102, D(1, 7, 9, 15): 103}
    for day in WEEKDAYS:
        for hh in (9, 13):
            ts = datetime.combine(day, time(hh, 15))
            if ts < D(1, 2, 13, 15):
                continue
            spec = (overrides or {}).get(ts)
            if spec is not None:
                o, h, l, c = spec
                market.candle(ts, m(o), m(l) if mirror else h, m(h) if mirror else l, m(c))
            else:
                market.flat_candle(ts, m(closes.get(ts, 106)))
    for day in WEEKDAYS[2:]:
        price = (bars or {}).get(day, 104)
        market.bars(day, (lambda t, f=price: tuple(m(v) for v in f(t))) if callable(price)
                    else m(price))
    return market.close()


def cfg_for(db, rule, **params):
    return make_cfg(db, SPOT, parameters={"exit_rule": rule, **params})


# (rule, candle overrides, expected exit_ts, expected exit_reason, final_trailing_stop)
CASES = {
    # the entry candle (Jan 7 09:15) closes 100 < the previous candle's open 102;
    # it completes at 13:15, so the exit is the 13:15 bar's open
    "close_below_prev_open": ({D(1, 7, 9, 15): (103, 108, 95, 100)},
                              D(1, 7, 13, 15), "close_lt_prev_open", 102.0),
    # Jan 8 09:15 opens 100 < the previous close 106: seen when that candle completes
    # (13:15), so the exit is one candle later than the gap (Pine's backtest too)
    "open_below_prev_close": ({D(1, 8, 9, 15): (100, 111, 95, 106)},
                              D(1, 8, 13, 15), "open_lt_prev_close", 106.0),
    # the last candle of Jan 7 (13:15) closes 100 < the slow MA ((103+100)/2 is not it:
    # the filter period is 3 → (102+103+100)/3 = 101.67), completing at the close:
    # the exit fills at the next session's open
    "close_below_slow_sma": ({D(1, 7, 13, 15): (103, 108, 95, 100)},
                             D(1, 8, 9, 15), "close_lt_slow_ma", 305 / 3),
    # the same candle against the fast MA (2): (103+100)/2 = 101.5
    "close_below_fast_sma": ({D(1, 7, 13, 15): (103, 108, 95, 100)},
                             D(1, 8, 9, 15), "close_lt_fast_ma", 102.5),
    # closes 103, 106, 108 (the stop), then 107 < 108 on Jan 8 13:15, which completes
    # at the close: filled at Jan 9 09:15
    "ratchet_close": ({D(1, 8, 9, 15): (106, 113, 101, 108),
                       D(1, 8, 13, 15): (108, 113, 102, 107)},
                      D(1, 9, 9, 15), "close_stop", 108.0),
}


@pytest.mark.parametrize("mirror", [False, True], ids=["long", "short"])
@pytest.mark.parametrize("rule", list(CASES))
def test_close_rule_exits_at_the_next_open(market, rule, mirror):
    overrides, exit_ts, reason, final_stop = CASES[rule]
    db = world(market, mirror, overrides)
    res = run_engine(cfg_for(db, rule, long_sma_filter_period=3))
    assert len(res) == 1
    rows = res[0].rows
    assert len(rows) == 1
    r = rows[0]
    assert r.direction == ("SHORT" if mirror else "LONG")
    assert r.entry_ts == D(1, 7, 9, 15)
    assert (r.exit_ts, r.exit_reason) == (exit_ts, reason)
    # filled at the open of that 5m bar
    assert r.exit_prices == [MIRROR - 104.0 if mirror else 104.0]
    assert r.initial_stop is None
    expected_stop = None if final_stop is None else (MIRROR - final_stop if mirror else final_stop)
    assert r.final_trailing_stop == pytest.approx(expected_stop)


@pytest.mark.parametrize("rule", ["close_below_prev_open", "close_below_fast_sma",
                                  "ratchet_close"])
def test_no_signal_candle_trigger_means_no_exit(market, rule):
    """A session-open gap far below any ATR stop does nothing under a close-based
    rule: those rules have no hard stop."""
    def gap(t):
        return (90.0, 104.0) if t == D(1, 8, 9, 15) else (104.0, 104.0)
    db = world(market, False, bars={date(2020, 1, 8): gap})
    res = run_engine(cfg_for(db, rule))[0]
    assert res.rows == [] and res.open_at_end == 1


def test_default_exit_rule_is_the_atr_stop(market):
    db = world(market, False)
    res = run_engine(make_cfg(db, SPOT))
    assert res[0].cell.params.exit_rule == "trailing_atr"


def test_state_entry_reenters_after_a_quick_exit(market):
    """Jan 8 09:15 closes 100 (< fast MA 103): exit at Jan 8 13:15. The 13:15 candle
    closes 106, back above the MA: state mode enters again (Jan 9 09:15); cross mode,
    waiting for a reset, does not."""
    db = world(market, False, {D(1, 8, 9, 15): (106, 111, 95, 100)})
    res = run_engine(cfg_for(db, "close_below_fast_sma", enable_short_positions=False,
                             entry_mode=["cross", "state"]))
    by_mode = {r.cell.params.entry_mode: r for r in res}
    cross, state = by_mode["cross"], by_mode["state"]
    assert [r.exit_ts for r in cross.rows] == [D(1, 8, 13, 15)] and cross.open_at_end == 0
    assert [r.exit_ts for r in state.rows] == [D(1, 8, 13, 15)]
    assert state.open_at_end == 1   # the second trade, entered Jan 9 09:15, is still open


def test_state_entry_never_enters_on_the_exit_candle_itself(market):
    """The exit fills at 13:15; the candle that ended then could not have signalled
    while the position was open, so the next entry candle is later than 13:15."""
    db = world(market, False, {D(1, 7, 9, 15): (103, 108, 95, 100)})
    res = run_engine(cfg_for(db, "close_below_prev_open", enable_short_positions=False,
                             entry_mode="state"))[0]
    assert [r.exit_ts for r in res.rows] == [D(1, 7, 13, 15)]
    # Jan 7 09:15's own candle (a state candidate) is not used: its entry would be
    # 13:15 == the exit; the next candidate, 13:15, enters at Jan 8 09:15
    assert res.open_at_end == 1


# --- config -------------------------------------------------------------------

def base_params(**kw):
    return {"timeframe": "4h", "sma_period": 2, "atr_period": 1, "atr_multiplier": 1.0, **kw}


def test_defaults_keep_combo_ids():
    p = Params(**base_params())
    assert (p.exit_rule, p.ma_type, p.entry_mode) == ("trailing_atr", "sma", "cross")
    assert p.combo_id == "tf4h_sma2_atr1_mult1_chk5m_nolsma_xatr_masma_entrycross_bothdir"


def test_combo_id_tags():
    p = Params(**base_params(exit_rule="ratchet_close", ma_type="ema", entry_mode="state"))
    assert p.combo_id == "tf4h_sma2_nolsma_xrcs_maema_entrystate_bothdir"


def test_exit_rule_sweep_collapses_unused_atr_settings(market):
    db = world(market, False)
    cells = expand_grid(parse_config(make_cfg(db, SPOT, parameters={
        "exit_rule": ["trailing_atr", "close_below_fast_sma", "ratchet_close"],
        "atr_multiplier": [1.0, 2.0], "atr_period": [1, 2]})))
    rules = [(c.params.exit_rule, c.params.atr_period, c.params.atr_multiplier) for c in cells]
    # trailing_atr keeps its 2x2 grid; each other rule is a single cell
    assert len([r for r in rules if r[0] == "trailing_atr"]) == 4
    assert [r for r in rules if r[0] != "trailing_atr"] == [
        ("close_below_fast_sma", 1, 1.0), ("ratchet_close", 1, 1.0)]
    assert len({c.params.combo_id for c in cells}) == len(cells)


def test_slow_sma_exit_keeps_its_period_even_without_the_filter(market):
    db = world(market, False)
    cells = expand_grid(parse_config(make_cfg(db, SPOT, parameters={
        "exit_rule": "close_below_slow_sma", "long_sma_filter_period": 20})))
    assert cells[0].params.long_sma_filter_period == 20
    assert cells[0].params.warmup_candles == 20


def test_invalid_values_are_rejected(market):
    from backtest_bot.config import ConfigError
    db = world(market, False)
    for key, bad in (("exit_rule", "stop"), ("ma_type", "wma"), ("entry_mode", "both")):
        with pytest.raises(ConfigError):
            parse_config(make_cfg(db, SPOT, parameters={key: bad}))


# --- indicators and signals ---------------------------------------------------------

def test_ma_type_switches_between_sma_and_ema():
    close = np.array([float(x) for x in
                      (10, 11, 12, 11, 13, 14, 13, 15, 16, 15, 17, 18)])
    candles = Candles(ts=[D(1, 2, 9, 15)] * len(close), open=close, high=close + 1,
                      low=close - 1, close=close)
    sma = compute_indicators(candles, Params(**base_params(sma_period=3)))
    ema = compute_indicators(candles, Params(**base_params(sma_period=3, ma_type="ema")))
    assert np.allclose(sma.sma, talib.SMA(close, 3), equal_nan=True)
    assert np.allclose(ema.sma, talib.EMA(close, 3), equal_nan=True)
    assert not np.allclose(sma.sma, ema.sma, equal_nan=True)
    assert ema.long_line is ema.sma and ema.slow_ma is None


def test_ma_type_applies_to_the_filter_ma():
    close = np.array([float(x) for x in range(1, 30)]) ** 1.2
    candles = Candles(ts=[D(1, 2, 9, 15)] * len(close), open=close, high=close + 1,
                      low=close - 1, close=close)
    p = Params(**base_params(sma_period=3, ma_type="ema", enable_long_sma_filter=True,
                             long_sma_filter_period=8))
    ind = compute_indicators(candles, p)
    slow = talib.EMA(close, 8)
    assert np.allclose(ind.slow_ma, slow, equal_nan=True)
    assert np.allclose(ind.long_line, np.maximum(talib.EMA(close, 3), slow), equal_nan=True)


def test_detect_states_marks_every_candle_beyond_the_line():
    close = np.array([1.0, 3.0, 4.0, 1.0, 0.5, 2.0])
    line = np.array([2.0, 2.0, 2.0, 2.0, 2.0, 2.0])
    assert detect_states(close, line, line) == [
        Cross(SHORT, 0), Cross(LONG, 1), Cross(LONG, 2), Cross(SHORT, 3), Cross(SHORT, 4)]
    assert detect_states(close, np.full(6, np.nan), np.full(6, np.nan)) == []


def test_slow_sma_exit_cells_get_distinct_ids(market):
    """Filter on/off x slow periods under close_below_slow_sma: every cell unique."""
    db = world(market, False)
    cells = expand_grid(parse_config(make_cfg(db, SPOT, parameters={
        "exit_rule": "close_below_slow_sma", "enable_long_sma_filter": [False, True],
        "long_sma_filter_period": [50, 100], "entry_mode": ["cross", "state"]})))
    ids = [c.params.combo_id for c in cells]
    assert len(ids) == len(set(ids)) == 8
    assert "tf4h_sma2_nolsma_xcss50_masma_entrycross_bothdir" in ids and "tf4h_sma2_lsma50_xcss50_masma_entrycross_bothdir" in ids
