"""futures_hedged (spec §7d): a future plus a bought protective option.

Reuses the test_engine base world: LONG entry Jan 7 09:15, entry ref 103, ATR 10,
atr_multiplier 1 → initial stop 93; exit on Jan 8 at 10:05. Futures (expiry Jan 30)
200 at entry, 195 at exit. PUTs on the Jan 30 expiry:

  strike   85   90   95  100  105  110
  entry   0.5  1.0  2.0  3.0  6.0  9.0    (Jan 7 09:16)
  exit    0.7  1.5  3.0  4.5  8.0 11.0    (Jan 8 10:05)

A weekly Jan 16 chain also exists; the hedge must ignore it.
"""

from __future__ import annotations

from datetime import date, datetime

import duckdb
import pytest

from backtest_bot.config import ConfigError, expand_grid, parse_config
from backtest_bot.costs import trade_costs
from backtest_bot.instruments import FuturesHedgedVehicle, nearest_strike
from backtest_bot.signals import LONG, SHORT, Signal
from backtest_bot.validation import DataValidationError, validate_coverage
from conftest import Market, make_cfg, run_engine
from test_engine import EXPIRY, WEEKDAYS, D, base_candles, drop_at, one

FH = {"symbol": "NIFTY", "instrument_type": "futures_hedged", "starting_capital": 100000.0,
      "lot_size": 1, "contract_multiplier": 50, "margin_pct": 0.12}
WEEKLY = date(2020, 1, 16)
ENTRY_LADDER = {85.0: 0.5, 90.0: 1.0, 95.0: 2.0, 100.0: 3.0, 105.0: 6.0, 110.0: 9.0}
EXIT_LADDER = {85.0: 0.7, 90.0: 1.5, 95.0: 3.0, 100.0: 4.5, 105.0: 8.0, 110.0: 11.0}


def hedged_world(m: Market, entry_ladder=None, exit_ladder=None, chain_expiry=EXPIRY,
                 extra=None) -> str:
    base_candles(m)
    for day in WEEKDAYS[2:]:
        m.bars(day, drop_at(D(1, 8, 10, 0), 100.5) if day == date(2020, 1, 8) else 104.0)
    m.expiry("futures", date(2019, 12, 26)).expiry("futures", EXPIRY)
    m.future(D(1, 6, 9, 16), 190.0, EXPIRY).future(D(1, 17, 15, 30), 190.0, EXPIRY)
    m.future(D(1, 7, 9, 16), 200.0, EXPIRY).future(D(1, 8, 10, 5), 195.0, EXPIRY)
    for e in (date(2019, 12, 26), WEEKLY, EXPIRY):
        m.expiry("options", e)
    # coverage rows for both chains
    m.option(D(1, 6, 9, 16), EXPIRY, "PUT", 50.0, 1.0)
    m.option(D(1, 17, 15, 30), EXPIRY, "PUT", 50.0, 1.0)
    # a weekly chain that must not be used (different prices make a mix-up visible)
    m.ladder(D(1, 7, 9, 16), WEEKLY, "PUT", {k: v + 100 for k, v in ENTRY_LADDER.items()})
    m.ladder(D(1, 7, 9, 16), chain_expiry, "PUT",
             ENTRY_LADDER if entry_ladder is None else entry_ladder)
    m.ladder(D(1, 8, 10, 5), chain_expiry, "PUT",
             EXIT_LADDER if exit_ladder is None else exit_ladder)
    for ts, strike, px in extra or []:
        m.option(ts, chain_expiry, "PUT", strike, px)
    return m.close()


def run(db, **params):
    return one(run_engine(make_cfg(db, FH, parameters=params)))


# --- strike selection, end to end (LONG → put) ---------------------------------

@pytest.mark.parametrize("params, strike", [
    ({"hedge_mode": "strikes", "hedge_otm_strikes": 2}, 95.0),   # ATM 105, two down
    ({"hedge_mode": "pct", "hedge_otm_pct": 5}, 100.0),          # 103 × 0.95 = 97.85
    ({"hedge_mode": "stop"}, 95.0),                              # initial stop 93
])
def test_long_buys_future_and_put_on_the_futures_expiry(market, params, strike):
    r = run(hedged_world(market), **params).rows[0]
    fut, hedge = r.fill.legs
    assert (r.direction, r.exit_reason) == ("LONG", "trailing_stop")
    assert (fut.side, fut.entry_price, fut.option_type, fut.strike) == ("buy", 200.0, None, None)
    assert (hedge.side, hedge.option_type, hedge.strike) == ("buy", "PUT", strike)
    assert fut.expiry == hedge.expiry == r.fill.expiry == EXPIRY   # not the Jan 16 weekly
    assert hedge.entry_price == ENTRY_LADDER[strike]
    assert r.exit_prices == [195.0, EXIT_LADDER[strike]]


def test_pnl_margin_and_costs(market):
    r = run(hedged_world(market), hedge_mode="stop").rows[0]
    # future (195 − 200) × 50 = −250; put 95 (3.0 − 2.0) × 50 = +50
    assert r.gross_pnl == -250.0 + 50.0
    assert r.margin_required == (0.12 * 200.0 + 2.0) * 50
    expected = trade_costs([("options", 2.0, 50, "buy"), ("futures", 200.0, 50, "buy"),
                            ("futures", 195.0, 50, "sell"), ("options", 3.0, 50, "sell")])
    assert r.costs == expected
    assert r.net_pnl == r.gross_pnl - expected.total


def test_strikes_mode_off_the_chain_is_no_data_entry(market):
    # ATM 105 is index 4: four down is 85, the lowest listed strike
    r = run(hedged_world(market), hedge_mode="strikes", hedge_otm_strikes=4).rows[0]
    assert r.fill.legs[1].strike == 85.0
    # five down runs off the chain
    m2 = Market(market.path.with_name("m2.duckdb"))
    r = run(hedged_world(m2), hedge_mode="strikes", hedge_otm_strikes=5).rows[0]
    assert r.exit_reason == "no_data_entry"


def test_no_chain_on_the_futures_expiry_is_no_data_entry(market):
    # the only priced chain at entry is the weekly: the hedge never falls back to it
    db = hedged_world(market, chain_expiry=date(2020, 2, 27))
    r = run(db, hedge_mode="stop").rows[0]
    assert r.exit_reason == "no_data_entry" and r.fill is None


def test_missing_hedge_exit_is_no_data_exit(market):
    exit_ladder = {k: v for k, v in EXIT_LADDER.items() if k != 95.0}
    r = run(hedged_world(market, exit_ladder=exit_ladder), hedge_mode="stop").rows[0]
    assert r.exit_reason == "no_data_exit"
    assert r.exit_prices == [195.0, None] and r.net_pnl is None


def test_marks_value_both_legs(market):
    # put 95 dips to 1.5 at 12:00 on Jan 7; the future stays at 200 until the exit
    db = hedged_world(market, extra=[(D(1, 7, 12, 0), 95.0, 1.5)])
    r = run(db, hedge_mode="stop").rows[0]
    assert r.worst_open_pnl == (1.5 - 2.0) * 50


# --- strike selection, unit level (both directions) ----------------------------

def _vehicle(**params) -> FuturesHedgedVehicle:
    cfg = parse_config(make_cfg("unused.duckdb", FH, parameters=params))
    return FuturesHedgedVehicle(expand_grid(cfg)[0], con=None, lookahead=1)


def _sig(direction):
    return Signal(direction, 0, datetime(2020, 1, 6, 13, 15), datetime(2020, 1, 7, 9, 15),
                  entry_ref_price=103.0, atr_at_crossover=10.0)


STRIKES = [85.0, 90.0, 95.0, 100.0, 105.0, 110.0, 115.0, 120.0]


@pytest.mark.parametrize("params, put, call", [
    # ATM 105 (tie-free); two strikes out
    ({"hedge_mode": "strikes", "hedge_otm_strikes": 2}, 95.0, 115.0),
    # 103 × 0.95 = 97.85 → 100; 103 × 1.05 = 108.15 → 110
    ({"hedge_mode": "pct", "hedge_otm_pct": 5}, 100.0, 110.0),
    # stop 93 → 95 (LONG); stop 113 → 115 (SHORT)
    ({"hedge_mode": "stop"}, 95.0, 115.0),
])
def test_hedge_strike_per_mode(params, put, call):
    v = _vehicle(**params)
    assert v.hedge_strike(_sig(LONG), STRIKES, "PUT") == put
    assert v.hedge_strike(_sig(SHORT), STRIKES, "CALL") == call


def test_nearest_strike_tie_goes_out_of_the_money():
    assert nearest_strike([95.0, 100.0], 97.5, "PUT") == 95.0
    assert nearest_strike([95.0, 100.0], 97.5, "CALL") == 100.0


# --- config -------------------------------------------------------------------

def test_grid_mode_values_collapse_and_combo_ids():
    cfg = parse_config(make_cfg("x.duckdb", FH, parameters={
        "hedge_mode": ["strikes", "pct", "stop"], "hedge_otm_strikes": [2, 4],
        "hedge_otm_pct": [1, 2.5]}))
    ids = [c.combo_id for c in expand_grid(cfg)]
    base = "tf4h_sma2_atr1_mult1_chk5m_dte7"
    tail = "_nolsma_xatr_masma_entrycross_bothdir"
    assert ids == [f"{base}_{m}_fcbd1{tail}" for m in ("fhs2", "fhs4", "fhp1", "fhp2.5", "fhstop")]


def test_hedge_keys_do_not_touch_other_types():
    fut = {**FH, "instrument_type": "futures"}
    opt = {k: v for k, v in FH.items() if k != "margin_pct"} | {"instrument_type": "options"}
    cfg = parse_config(make_cfg("x.duckdb", parameters={
        "hedge_mode": ["strikes", "stop"], "hedge_otm_strikes": [2, 4]},
        instrument_list=[fut, opt]))
    ids = [c.combo_id for c in expand_grid(cfg)]
    assert ids == ["tf4h_sma2_atr1_mult1_chk5m_dte7_sigidx_fcbd1_norollfc_nolsma_xatr_masma_entrycross_bothdir",
                   "tf4h_sma2_atr1_mult1_chk5m_dte7_hedge1_credit_fcbd1_norollfc_nolsma_xatr_masma_entrycross_bothdir"]


@pytest.mark.parametrize("params, needle", [
    ({}, "hedge_mode is required"),
    ({"hedge_mode": ["strikes", "stop"]}, "hedge_otm_strikes is required"),
    ({"hedge_mode": "pct"}, "hedge_otm_pct is required"),
    ({"hedge_mode": "delta"}, "hedge_mode"),
])
def test_hedge_keys_required_by_mode(params, needle):
    with pytest.raises(ConfigError) as e:
        parse_config(make_cfg("x.duckdb", FH, parameters=params))
    assert any(needle in p for p in e.value.problems)


def test_margin_pct_required():
    inst = {k: v for k, v in FH.items() if k != "margin_pct"}
    with pytest.raises(ConfigError) as e:
        parse_config(make_cfg("x.duckdb", inst, parameters={"hedge_mode": "stop"}))
    assert any("margin_pct" in p for p in e.value.problems)


# --- startup validation ---------------------------------------------------------

def test_validation_needs_both_derivative_tables(market):
    db = hedged_world(market)
    con = duckdb.connect(db)
    con.execute("DELETE FROM option_expiries")
    con.close()
    cfg = parse_config(make_cfg(db, FH, parameters={"hedge_mode": "stop"}))
    con = duckdb.connect(db, read_only=True)
    try:
        with pytest.raises(DataValidationError) as e:
            validate_coverage(con, cfg, expand_grid(cfg))
    finally:
        con.close()
    assert "option_expiries" in str(e.value)
