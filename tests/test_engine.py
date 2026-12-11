"""End-to-end engine scenarios on a hand-built market (spec §3–§8, §7c).

The base world (sma_period 2, atr_period 1, atr_multiplier 1, warm-up 3):

4h candles use open = close unless given, high = max(o,c)+5, low = min(o,c)-5,
so every true range is 10 and ATR(1) = 10 while |Δclose| ≤ 5.

  Jan 2 13:15, Jan 3 09:15/13:15   close 100, 101, 99   warm-up (the SHORT on
                                      Jan 3 13:15 is before the window)
  Jan 6 09:15  close  97   SMA 98    → below
  Jan 6 13:15  close 102   SMA 99.5  → above: LONG cross (ATR 10)
  Jan 7 09:15  open 103 close 103    entry candle: entry ref 103, initial stop 103-10 = 93
                                      completes 13:15: hh 108 → stop 98
  Jan 7 13:15  close 106             completes 15:30: hh 111 → stop 101
  Jan 8 09:15 … Jan 17 13:15  close 106 (ties: no further cross)

5m bars: 104 everywhere unless a scenario says otherwise. Futures (expiry Jan 30):
200 at the entry minute (Jan 7 09:16), 195 at the exit minute.
"""

from __future__ import annotations

from datetime import date, datetime, time

import pytest

from backtest_bot.costs import trade_costs
from backtest_bot.engine import check_candle_bounds, check_completions
from backtest_bot.metrics import summarize
from conftest import Market, make_cfg, run_engine

D = lambda m, d, h=0, mi=0: datetime(2020, m, d, h, mi)  # noqa: E731
WEEKDAYS = [date(2020, 1, d) for d in (2, 3, 6, 7, 8, 9, 10, 13, 14, 15, 16, 17)]
EXPIRY = date(2020, 1, 30)
FUT = {"symbol": "NIFTY", "instrument_type": "futures", "starting_capital": 100000.0,
       "lot_size": 1, "contract_multiplier": 50, "margin_pct": 0.12}
OPT = {"symbol": "NIFTY", "instrument_type": "options", "starting_capital": 100000.0,
       "lot_size": 1, "contract_multiplier": 50}
SPOT = {"symbol": "NIFTY", "instrument_type": "spot", "starting_capital": 100000.0,
        "lot_size": 10}


def base_candles(m: Market, overrides: dict | None = None) -> None:
    closes = {D(1, 2, 13, 15): 100, D(1, 3, 9, 15): 101, D(1, 3, 13, 15): 99,
              D(1, 6, 9, 15): 97, D(1, 6, 13, 15): 102, D(1, 7, 9, 15): 103,
              D(1, 7, 13, 15): 106}
    for day in WEEKDAYS:
        for hh in (9, 13):
            ts = datetime.combine(day, time(hh, 15))
            if ts < D(1, 2, 13, 15):
                continue
            c = closes.get(ts, 106)
            spec = (overrides or {}).get(ts)
            if spec is not None:
                m.candle(ts, *spec)
            else:
                m.flat_candle(ts, c)


def base_world(m: Market, day8=104, bars: dict | None = None, candles=None,
               futures: dict | None = None, kind="futures") -> str:
    base_candles(m, candles)
    for day in WEEKDAYS[2:]:
        price = (bars or {}).get(day, day8 if day == date(2020, 1, 8) else 104)
        if isinstance(price, tuple):
            m.bars(day, price[0], skip=price[1])
        else:
            m.bars(day, price)
    if kind == "futures":
        m.expiry("futures", date(2019, 12, 26)).expiry("futures", EXPIRY)
        m.future(D(1, 6, 9, 16), 190.0, EXPIRY).future(D(1, 17, 15, 30), 190.0, EXPIRY)
        prices = {D(1, 7, 9, 16): 200.0, D(1, 8, 10, 5): 195.0}
        prices.update(futures or {})
        for ts, px in prices.items():
            if px is not None or ts in (futures or {}):
                m.future(ts, px, EXPIRY)
    return m.close()


def drop_at(ts: datetime, close: float, open_: float = 104.0):
    """5m price function: 104 until the bar at `ts`, which goes open_→close, then close."""
    def f(t):
        if t < ts:
            return 104.0, 104.0
        if t == ts:
            return open_, close
        return close, close
    return f


def one(results):
    assert len(results) == 1
    return results[0]


# --- futures: the basic trade -----------------------------------------------------

def test_futures_long_trailing_stop(market):
    db = base_world(market, bars={date(2020, 1, 8): drop_at(D(1, 8, 10, 0), 100.5)})
    res = one(run_engine(make_cfg(db, FUT)))
    assert len(res.rows) == 1
    r = res.rows[0]
    assert (r.direction, r.entry_ts, r.exit_ts) == ("LONG", D(1, 7, 9, 15), D(1, 8, 10, 5))
    assert r.entry_price == 103.0
    assert r.initial_stop == 93.0
    assert r.final_trailing_stop == 101.0
    assert r.exit_reason == "trailing_stop"
    assert r.fill.legs[0].entry_price == 200.0 and r.exit_prices == [195.0]
    assert r.fill.legs[0].side == "buy" and r.fill.legs[0].expiry == EXPIRY
    assert (r.lots, r.quantity) == (1, 50)
    assert r.margin_required == 0.12 * 200.0 * 50
    assert r.equity_at_entry == 100000.0
    assert r.gross_pnl == -250.0
    expected = trade_costs([("futures", 200.0, 50, "buy"), ("futures", 195.0, 50, "sell")])
    assert r.costs == expected
    assert r.net_pnl == -250.0 - expected.total
    assert (r.data_gap_count, r.total_gap_minutes) == (0, 0)
    assert res.open_at_end == 0


def test_close_equal_to_stop_is_not_a_breach(market):
    db = base_world(market, bars={date(2020, 1, 8): drop_at(D(1, 8, 10, 0), 101.0)},
                    futures={D(1, 17, 15, 30): 190.0})
    r = one(run_engine(make_cfg(db, FUT))).rows[0]
    assert r.exit_reason == "force_close"   # never breached; closed on the last day


def test_market_open_gap_exits_at_the_open(market):
    # Jan 8 opens at 99, below the 101 stop, and closes back above it.
    db = base_world(market, bars={date(2020, 1, 8): drop_at(D(1, 8, 9, 15), 104.0, open_=99.0)},
                    futures={D(1, 8, 9, 16): 196.0})
    r = one(run_engine(make_cfg(db, FUT))).rows[0]
    assert (r.exit_ts, r.exit_reason) == (D(1, 8, 9, 15), "open_gap")
    assert r.exit_prices == [196.0]
    assert r.gross_pnl == (196.0 - 200.0) * 50


def test_first_bar_open_not_beyond_but_close_beyond_exits_at_the_close(market):
    # Jan 8 09:15 opens 104 (above the 101 stop) and closes 100: the open check passes,
    # then the same bar's close completes the first check candle and breaches.
    db = base_world(market, bars={date(2020, 1, 8): drop_at(D(1, 8, 9, 15), 100.0)},
                    futures={D(1, 8, 9, 20): 197.0})
    r = one(run_engine(make_cfg(db, FUT))).rows[0]
    assert (r.exit_ts, r.exit_reason, r.exit_prices) == (D(1, 8, 9, 20), "trailing_stop", [197.0])


def test_intraday_gap_counts_but_gets_no_open_check(market):
    missing = {time(10, 0), time(10, 5), time(10, 10), time(10, 15), time(10, 20), time(10, 25)}
    def f(t):
        if t < D(1, 8, 10, 30):
            return 104.0, 104.0
        return (100.0, 104.0) if t == D(1, 8, 10, 30) else (100.0, 100.0)
    db = base_world(market, bars={date(2020, 1, 8): (f, missing)},
                    futures={D(1, 8, 10, 40): 194.0})
    r = one(run_engine(make_cfg(db, FUT))).rows[0]
    # 09:55 → 10:30 is 35 minutes > 15: one gap, 30 missing minutes. The 10:30 bar opens
    # at 100 (beyond 101) but closes 104: a gap bar is tested on its close only. The
    # 10:35 bar closes 100 → exit at 10:40.
    assert (r.data_gap_count, r.total_gap_minutes) == (1, 30)
    assert (r.exit_ts, r.exit_reason, r.exit_prices) == (D(1, 8, 10, 40), "trailing_stop",
                                                         [194.0])


# --- stop check timing (spec §4, matching the live bot) -------------------------------

def test_breach_test_uses_the_stop_before_a_ratchet_at_the_same_time(market):
    # The entry candle completes at Jan 7 13:15 and moves the stop 93 → 98. The 13:10 bar
    # (its check candle also ends 13:15) closes 97: beyond 98 only, so no exit. The next
    # check candle (13:15 bar, close 97) is tested against 98 → exit at 13:20.
    db = base_world(market, bars={date(2020, 1, 7): drop_at(D(1, 7, 13, 10), 97.0)},
                    futures={D(1, 7, 13, 20): 194.0})
    r = one(run_engine(make_cfg(db, FUT))).rows[0]
    assert (r.exit_ts, r.exit_reason, r.final_trailing_stop) == (
        D(1, 7, 13, 20), "trailing_stop", 98.0)
    assert r.exit_prices == [194.0]


def test_breach_on_the_last_check_candle_is_discarded_and_open_gap_decides(market):
    # Jan 8's last bar closes 100 < 101: the market is closed when that candle completes,
    # so no exit. Jan 9 opens at 100, still beyond the stop → open_gap at the open.
    def jan9(t):
        return (100.0, 102.0) if t == D(1, 9, 9, 15) else (102.0, 102.0)
    db = base_world(market, bars={date(2020, 1, 8): drop_at(D(1, 8, 15, 25), 100.0),
                                  date(2020, 1, 9): jan9},
                    futures={D(1, 9, 9, 16): 193.0})
    r = one(run_engine(make_cfg(db, FUT))).rows[0]
    assert (r.exit_ts, r.exit_reason, r.exit_prices) == (D(1, 9, 9, 15), "open_gap", [193.0])
    assert r.breaches_discarded == 1


def test_breach_on_the_last_check_candle_keeps_the_position_if_the_open_recovers(market):
    db = base_world(market, bars={date(2020, 1, 8): drop_at(D(1, 8, 15, 25), 100.0),
                                  date(2020, 1, 9): 102.0},
                    futures={D(1, 17, 15, 30): 190.0})
    res = one(run_engine(make_cfg(db, FUT)))
    r = res.rows[0]
    assert (r.exit_ts, r.exit_reason) == (D(1, 17, 15, 30), "force_close")
    assert r.breaches_discarded == 1
    s = summarize(res, dynamic_sizing=False)
    assert s.breaches_discarded == 1


@pytest.mark.parametrize("check", [None, "5m"])
def test_5m_check_is_the_default_and_a_mid_session_breach_is_unchanged(market, check):
    # A breach on an ordinary mid-session 5m bar exits at that bar's close, as before.
    db = base_world(market, bars={date(2020, 1, 8): drop_at(D(1, 8, 10, 0), 100.5)})
    params = {} if check is None else {"stop_check_timeframe": check}
    res = one(run_engine(make_cfg(db, FUT, params)))
    assert res.cell.combo_id == "tf4h_sma2_atr1_mult1_chk5m_dte7_sigidx_fcbd1_norollfc_nolsma_xatr_masma_entrycross_bothdir"
    r = res.rows[0]
    assert (r.exit_ts, r.exit_reason, r.final_trailing_stop) == (
        D(1, 8, 10, 5), "trailing_stop", 101.0)


def hourly_world(m: Market, jan7, futures: dict) -> str:
    """1h candles 09:15…15:15. Jan 3: warm-up. Jan 6: 09:15 close 97 (below SMA 98),
    10:15 close 102 → LONG (ATR 10); entry 11:15 at open 103, stop 93. The entry candle
    (high 108) completes 12:15 → stop 98; later candles close 103 (ties, no signal)."""
    closes = {datetime.combine(date(2020, 1, 3), time(h, 15)): c
              for h, c in zip(range(9, 16), (100, 101, 99, 100, 101, 100, 99))}
    closes[D(1, 6, 9, 15)] = 97
    closes[D(1, 6, 10, 15)] = 102
    for day in (date(2020, 1, 3), date(2020, 1, 6), date(2020, 1, 7), date(2020, 1, 8)):
        for h in range(9, 16):
            ts = datetime.combine(day, time(h, 15))
            m.flat_candle(ts, closes.get(ts, 103), tf="1h")
    m.bars(date(2020, 1, 6), 104.0).bars(date(2020, 1, 7), jan7).bars(date(2020, 1, 8), 104.0)
    m.expiry("futures", EXPIRY)
    m.future(D(1, 6, 11, 16), 200.0, EXPIRY).future(D(1, 8, 15, 30), 190.0, EXPIRY)
    for ts, px in futures.items():
        m.future(ts, px, EXPIRY)
    return m.close()


@pytest.mark.parametrize("check, exit_ts", [("15m", D(1, 7, 11, 30)), ("5m", D(1, 7, 10, 20))])
def test_15m_check_with_1h_signal_tests_only_15m_closes(market, check, exit_ts):
    # Jan 7: the 10:15 bar closes 97 (beyond the 98 stop) inside the 10:15–10:30 check
    # candle, which closes back at 104. The 11:25 bar closes the 11:15–11:30 candle at 97.
    def jan7(t):
        if t in (D(1, 7, 10, 15), D(1, 7, 11, 25)):
            return 104.0, 97.0
        return 104.0, 104.0
    db = hourly_world(market, jan7, {D(1, 7, 10, 20): 195.0, D(1, 7, 11, 30): 194.0})
    cfg = make_cfg(db, FUT, {"timeframe": "1h", "stop_check_timeframe": check},
                   end_date=date(2020, 1, 8))
    r = one(run_engine(cfg)).rows[0]
    assert (r.entry_ts, r.initial_stop, r.final_trailing_stop) == (D(1, 6, 11, 15), 93.0, 98.0)
    assert (r.exit_ts, r.exit_reason) == (exit_ts, "trailing_stop")


def test_force_close_day_before_expiry(tmp_path):
    m2 = Market(tmp_path / "fc.duckdb")
    base_candles(m2)
    for day in WEEKDAYS[2:]:
        m2.bars(day, 104.0)
    m2.expiry("futures", date(2019, 12, 26)).expiry("futures", date(2020, 1, 9))
    m2.expiry("futures", EXPIRY)
    m2.future(D(1, 6, 9, 16), 190.0, EXPIRY).future(D(1, 17, 15, 30), 190.0, EXPIRY)
    m2.future(D(1, 7, 9, 16), 200.0, date(2020, 1, 9))
    m2.future(D(1, 8, 15, 30), 198.0, date(2020, 1, 9))
    db2 = m2.close()
    r = one(run_engine(make_cfg(db2, FUT, {"days_to_expiry": 0}))).rows[0]
    # expiry Jan 9, fcbd 1 → force-close on Jan 8's last bar, stamped 15:30
    assert (r.exit_ts, r.exit_reason, r.exit_prices) == (D(1, 8, 15, 30), "force_close", [198.0])
    assert r.fill.expiry == date(2020, 1, 9)


def test_no_data_entry_is_recorded_and_rearms(market):
    db = base_world(market, futures={D(1, 7, 9, 16): None})
    res = one(run_engine(make_cfg(db, FUT)))
    assert [r.exit_reason for r in res.rows] == ["no_data_entry"]
    r = res.rows[0]
    assert r.entry_price == 103.0 and r.fill is None and r.net_pnl is None


def test_null_close_first_row_is_a_skip(market):
    # 09:15 row with NULL close comes first in the lookahead window → skip,
    # even though 09:16 has a price.
    db = base_world(market, futures={D(1, 7, 9, 15): None})
    res = one(run_engine(make_cfg(db, FUT)))
    assert res.rows[0].exit_reason == "no_data_entry"


def test_lookahead_zero_cannot_reach_0916(market):
    db = base_world(market)
    res = one(run_engine(make_cfg(db, FUT, data_lookahead=0)))
    assert res.rows[0].exit_reason == "no_data_entry"


def test_no_data_exit(market):
    db = base_world(market, bars={date(2020, 1, 8): drop_at(D(1, 8, 10, 0), 100.5)},
                    futures={D(1, 8, 10, 5): None})
    res = one(run_engine(make_cfg(db, FUT)))
    r = res.rows[0]
    assert r.exit_reason == "no_data_exit"
    assert r.exit_ts == D(1, 8, 10, 5)
    assert r.gross_pnl is None and r.net_pnl is None and r.costs is None


# --- sizing ---------------------------------------------------------------------

def test_insufficient_margin_skip(market):
    db = base_world(market, bars={date(2020, 1, 8): drop_at(D(1, 8, 10, 0), 100.5)})
    cfg = make_cfg(db, dict(FUT, starting_capital=1000.0),
                   dynamic_position_sizing=True, margin_utilization=0.8)
    res = one(run_engine(cfg))
    r = res.rows[0]
    # margin per lot 0.12 × 200 × 50 = 1,200 > 0.8 × 1,000
    assert r.exit_reason == "insufficient_margin"
    assert (r.lots, r.equity_at_entry, r.net_pnl) == (0, 1000.0, None)


def test_dynamic_sizing_with_cap(market):
    db = base_world(market, bars={date(2020, 1, 8): drop_at(D(1, 8, 10, 0), 100.5)})
    cfg = make_cfg(db, dict(FUT, max_lots=5), dynamic_position_sizing=True,
                   margin_utilization=0.8)
    r = one(run_engine(cfg)).rows[0]
    # floor(80,000 / 1,200) = 66, capped at 5
    assert (r.lots, r.quantity) == (5, 250)
    assert r.margin_required == 5 * (0.12 * 200.0 * 50)
    assert r.gross_pnl == -5.0 * 250


# --- spot -------------------------------------------------------------------------

def test_spot_fixed_lot_size(market):
    db = base_world(market, bars={date(2020, 1, 8): drop_at(D(1, 8, 10, 0), 100.5)},
                    kind="spot")
    cfg = make_cfg(db, SPOT)
    r = one(run_engine(cfg)).rows[0]
    assert r.fill.legs[0].entry_price == 103.0       # entry-candle open
    assert r.exit_prices == [100.5]                  # breaching bar's close
    assert (r.quantity, r.margin_required) == (10, 1030.0)
    assert r.gross_pnl == (100.5 - 103.0) * 10
    assert r.costs == trade_costs([("spot", 103.0, 10, "buy"), ("spot", 100.5, 10, "sell")])


def test_spot_open_at_end_has_no_row(market):
    db = base_world(market, kind="spot")
    res = one(run_engine(make_cfg(db, SPOT)))
    assert res.rows == [] and res.open_at_end == 1


# --- options ------------------------------------------------------------------------

def options_world(m: Market, ladder: dict, opt: str = "PUT",
                  exit_ladder: dict | None = None) -> str:
    """The base LONG (entry Jan 7 09:15, spot 103; exit Jan 8 10:05) on `opt` options."""
    base_candles(m)
    for day in WEEKDAYS[2:]:
        m.bars(day, drop_at(D(1, 8, 10, 0), 100.5) if day == date(2020, 1, 8) else 104.0)
    m.expiry("options", date(2019, 12, 26)).expiry("options", date(2020, 1, 16))
    m.expiry("options", EXPIRY)
    m.option(D(1, 6, 9, 16), EXPIRY, opt, 50.0, 1.0)
    m.option(D(1, 17, 15, 30), EXPIRY, opt, 50.0, 1.0)
    m.ladder(D(1, 7, 9, 16), date(2020, 1, 16), opt, ladder)
    m.ladder(D(1, 8, 10, 5), date(2020, 1, 16), opt,
             exit_ladder or {95.0: 2.0, 100.0: 4.0, 105.0: 8.0, 110.0: 11.0})
    return m.close()


DEBIT = {"spread_type": "debit"}


def test_options_bull_put_spread(market):
    db = options_world(market, {95.0: 1.0, 100.0: 3.0, 105.0: 6.0, 110.0: 9.0})
    r = one(run_engine(make_cfg(db, OPT))).rows[0]
    short, hedge = r.fill.legs
    # spot 103: nearest strike 105 (short, sold); one strike lower 100 (hedge, bought)
    assert (short.option_type, short.strike, short.side, short.entry_price) == ("PUT", 105.0, "sell", 6.0)
    assert (hedge.strike, hedge.side, hedge.entry_price) == (100.0, "buy", 3.0)
    assert short.expiry == date(2020, 1, 16)        # nearest expiry ≥ Jan 7 + 7
    assert r.exit_prices == [8.0, 4.0]
    assert r.gross_pnl == ((6.0 - 3.0) - (8.0 - 4.0)) * 50
    assert r.margin_required == 5.0 * 50
    assert r.costs == trade_costs([("options", 6.0, 50, "sell"), ("options", 3.0, 50, "buy"),
                                   ("options", 8.0, 50, "buy"), ("options", 4.0, 50, "sell")])


def test_options_null_close_strike_is_not_a_candidate(market):
    db = options_world(market, {95.0: 1.0, 100.0: 3.0, 105.0: None, 110.0: 9.0})
    r = one(run_engine(make_cfg(db, OPT))).rows[0]
    assert [leg.strike for leg in r.fill.legs] == [100.0, 95.0]


def test_options_not_enough_hedge_strikes(market):
    db = options_world(market, {105.0: 6.0, 110.0: 9.0})
    r = one(run_engine(make_cfg(db, OPT))).rows[0]
    assert r.exit_reason == "no_data_entry"


# --- options: debit spreads (spread_type: debit) -------------------------------------

def test_debit_long_is_a_bull_call_spread(market):
    db = options_world(market, {95.0: 10.0, 100.0: 7.0, 105.0: 4.0, 110.0: 2.0}, "CALL",
                       exit_ladder={95.0: 8.0, 100.0: 5.0, 105.0: 3.0, 110.0: 1.5})
    res = one(run_engine(make_cfg(db, OPT, DEBIT)))
    assert res.cell.combo_id.split("_nolsma")[0].endswith("_hedge1_debit_fcbd1_norollfc")
    r = res.rows[0]
    atm, otm = r.fill.legs
    # spot 103: ATM 105 bought; one listed strike higher, 110, sold
    assert (atm.option_type, atm.strike, atm.side, atm.entry_price) == ("CALL", 105.0, "buy", 4.0)
    assert (otm.option_type, otm.strike, otm.side, otm.entry_price) == ("CALL", 110.0, "sell", 2.0)
    assert r.exit_prices == [3.0, 1.5]
    assert r.gross_pnl == ((3.0 - 4.0) + (2.0 - 1.5)) * 50        # -25
    assert r.margin_required == (4.0 - 2.0) * 50                  # net debit paid
    assert r.costs == trade_costs([("options", 4.0, 50, "buy"), ("options", 2.0, 50, "sell"),
                                   ("options", 1.5, 50, "buy"), ("options", 3.0, 50, "sell")])


def test_debit_non_positive_net_debit_is_no_data_entry(market):
    db = options_world(market, {100.0: 3.0, 105.0: 2.0, 110.0: 2.0}, "CALL")
    r = one(run_engine(make_cfg(db, OPT, DEBIT))).rows[0]
    assert r.exit_reason == "no_data_entry"


def test_debit_dynamic_sizing_uses_the_net_debit(market):
    db = options_world(market, {95.0: 10.0, 100.0: 7.0, 105.0: 4.0, 110.0: 2.0}, "CALL",
                       exit_ladder={95.0: 8.0, 100.0: 5.0, 105.0: 3.0, 110.0: 1.5})
    inst = {**OPT, "starting_capital": 1000.0}
    r = one(run_engine(make_cfg(db, inst, DEBIT, dynamic_position_sizing=True,
                                margin_utilization=0.5))).rows[0]
    assert r.lots == 5                       # floor(1000 × 0.5 / (2 × 50))


def short_options_world(m: Market, ladder: dict, exit_ladder: dict, opt: str) -> str:
    """A SHORT: Jan 8 09:15 crosses down (close 100 < SMA 103) and enters on the
    13:15 candle (open 100, stop 110). 5m bars stay at 104, so it is force-closed
    on Jan 15 at 15:30 (Jan 16 expiry, fcbd 1)."""
    base_candles(m, {D(1, 8, 9, 15): (106, 106, 96, 100),
                     D(1, 8, 13, 15): (100, 105, 95, 100)})
    for day in WEEKDAYS[2:]:
        m.bars(day, 104.0)
    jan16 = date(2020, 1, 16)
    m.expiry("options", date(2019, 12, 26)).expiry("options", jan16)
    m.expiry("options", EXPIRY)
    m.option(D(1, 6, 9, 16), EXPIRY, opt, 50.0, 1.0)
    m.option(D(1, 17, 15, 30), EXPIRY, opt, 50.0, 1.0)
    m.ladder(D(1, 8, 13, 16), jan16, opt, ladder)
    m.ladder(D(1, 15, 15, 30), jan16, opt, exit_ladder)
    return m.close()


def test_debit_short_is_a_bear_put_spread(market):
    db = short_options_world(market, {90.0: 1.0, 95.0: 2.0, 100.0: 4.0, 105.0: 7.0},
                             {90.0: 0.2, 95.0: 0.5, 100.0: 1.0, 105.0: 2.0}, "PUT")
    r = one(run_engine(make_cfg(db, OPT, {**DEBIT, "enable_long_positions": False}))).rows[0]
    assert (r.direction, r.entry_ts, r.exit_reason) == ("SHORT", D(1, 8, 13, 15), "force_close")
    atm, otm = r.fill.legs
    # spot 100: ATM 100 bought; one listed strike lower, 95, sold
    assert (atm.option_type, atm.strike, atm.side, atm.entry_price) == ("PUT", 100.0, "buy", 4.0)
    assert (otm.option_type, otm.strike, otm.side, otm.entry_price) == ("PUT", 95.0, "sell", 2.0)
    assert r.exit_prices == [1.0, 0.5]
    assert r.gross_pnl == ((1.0 - 4.0) + (2.0 - 0.5)) * 50        # -75
    assert r.margin_required == 2.0 * 50


def test_credit_short_is_a_bear_call_spread(market):
    db = short_options_world(market, {95.0: 7.0, 100.0: 4.0, 105.0: 2.0, 110.0: 1.0},
                             {95.0: 9.0, 100.0: 5.0, 105.0: 2.5, 110.0: 1.0}, "CALL")
    r = one(run_engine(make_cfg(db, OPT, {"enable_long_positions": False}))).rows[0]
    atm, otm = r.fill.legs
    assert (atm.option_type, atm.strike, atm.side) == ("CALL", 100.0, "sell")
    assert (otm.option_type, otm.strike, otm.side) == ("CALL", 105.0, "buy")
    assert r.gross_pnl == ((4.0 - 2.0) - (5.0 - 2.5)) * 50        # -25
    assert r.margin_required == 5.0 * 50


# --- options: long option (spread_type: long_option) ---------------------------------

LONG_OPT = {"spread_type": "long_option"}


def test_long_option_long_buys_the_atm_call(market):
    db = options_world(market, {95.0: 10.0, 100.0: 7.0, 105.0: 4.0, 110.0: 2.0}, "CALL",
                       exit_ladder={95.0: 8.0, 100.0: 5.0, 105.0: 3.0, 110.0: 1.5})
    res = one(run_engine(make_cfg(db, OPT, LONG_OPT)))
    assert res.cell.combo_id.split("_nolsma")[0].endswith("_dte7_longopt_fcbd1_norollfc")
    r = res.rows[0]
    (leg,) = r.fill.legs
    # spot 103: nearest listed strike 105, bought; nothing sold against it
    assert (leg.option_type, leg.strike, leg.side, leg.entry_price) == ("CALL", 105.0, "buy", 4.0)
    assert leg.expiry == date(2020, 1, 16)
    assert r.exit_prices == [3.0]
    assert r.gross_pnl == (3.0 - 4.0) * 50                        # -50
    assert r.margin_required == 4.0 * 50                          # the premium paid
    assert r.costs == trade_costs([("options", 4.0, 50, "buy"), ("options", 3.0, 50, "sell")])
    assert r.net_pnl == r.gross_pnl - r.costs.total


def test_long_option_short_buys_the_atm_put(market):
    db = short_options_world(market, {90.0: 1.0, 95.0: 2.0, 100.0: 4.0, 105.0: 7.0},
                             {90.0: 3.0, 95.0: 4.5, 100.0: 6.0, 105.0: 9.0}, "PUT")
    r = one(run_engine(make_cfg(db, OPT, {**LONG_OPT, "enable_long_positions": False}))).rows[0]
    assert (r.direction, r.exit_reason) == ("SHORT", "force_close")
    (leg,) = r.fill.legs
    # spot 100: ATM 100 PUT bought
    assert (leg.option_type, leg.strike, leg.side, leg.entry_price) == ("PUT", 100.0, "buy", 4.0)
    assert r.exit_prices == [6.0]
    assert r.gross_pnl == (6.0 - 4.0) * 50          # a bought put gains when its price rises
    assert r.margin_required == 4.0 * 50


def test_long_option_needs_no_otm_strike(market):
    # Only the ATM strike is listed: a spread would skip, the long option fills.
    db = options_world(market, {105.0: 4.0}, "CALL", exit_ladder={105.0: 3.0})
    r = one(run_engine(make_cfg(db, OPT, LONG_OPT))).rows[0]
    assert [leg.strike for leg in r.fill.legs] == [105.0]
    assert r.exit_reason == "trailing_stop"


def test_long_option_strike_tie_goes_to_the_lower_strike(market):
    db = options_world(market, {100.0: 5.0, 106.0: 2.0}, "CALL",
                       exit_ladder={100.0: 4.0, 106.0: 1.0})
    r = one(run_engine(make_cfg(db, OPT, LONG_OPT))).rows[0]
    assert r.fill.legs[0].strike == 100.0           # spot 103: 100 and 106 both 3 away


def test_long_option_zero_premium_is_no_data_entry(market):
    db = options_world(market, {100.0: 0.0, 105.0: 0.0, 110.0: 0.0}, "CALL")
    r = one(run_engine(make_cfg(db, OPT, LONG_OPT))).rows[0]
    assert r.exit_reason == "no_data_entry"


def test_long_option_missing_exit_price_is_no_data_exit(market):
    db = options_world(market, {100.0: 7.0, 105.0: 4.0, 110.0: 2.0}, "CALL",
                       exit_ladder={100.0: 5.0, 110.0: 1.5})
    r = one(run_engine(make_cfg(db, OPT, LONG_OPT))).rows[0]
    assert r.exit_reason == "no_data_exit"
    assert r.gross_pnl is None and r.costs is None


def test_long_option_dynamic_sizing_uses_the_premium(market):
    db = options_world(market, {100.0: 7.0, 105.0: 4.0, 110.0: 2.0}, "CALL",
                       exit_ladder={100.0: 5.0, 105.0: 3.0, 110.0: 1.5})
    inst = {**OPT, "starting_capital": 1000.0}
    r = one(run_engine(make_cfg(db, inst, LONG_OPT, dynamic_position_sizing=True,
                                margin_utilization=0.5))).rows[0]
    assert r.lots == 2                       # floor(1000 × 0.5 / (4 × 50))
    assert r.margin_required == 2 * 4.0 * 50


def test_long_option_trade_record_has_no_second_leg(market):
    from backtest_bot.report import trade_record
    db = options_world(market, {100.0: 7.0, 105.0: 4.0, 110.0: 2.0}, "CALL",
                       exit_ladder={100.0: 5.0, 105.0: 3.0, 110.0: 1.5})
    res = one(run_engine(make_cfg(db, OPT, LONG_OPT)))
    rec = trade_record(res.cell, res.rows[0])
    assert (rec["leg1_side"], rec["leg1_option_type"], rec["leg1_strike"]) == ("buy", "CALL", 105.0)
    assert (rec["leg1_entry_price"], rec["leg1_exit_price"]) == (4.0, 3.0)
    assert all(rec[f"leg2_{k}"] is None for k in
               ("side", "option_type", "strike", "expiry", "entry_price", "exit_price"))


# --- re-entry timing (CHANGE 7) -------------------------------------------------------

def test_immediate_reentry_opens_on_its_real_entry_bar(market):
    """Exit at Jan 8 15:15, before Jan 8's 13:15 candle (a SHORT cross) completes at
    15:30. The SHORT must open on Jan 9 09:15 and its entry candle must feed the
    trailing stop."""
    candles = {
        D(1, 8, 13, 15): (103, 108, 98, 103),   # SMA (106+103)/2 = 104.5 → SHORT cross, ATR 10
        **{datetime.combine(d, time(h, 15)): (100, 105, 95, 100)
           for d in WEEKDAYS[5:] for h in (9, 13)},  # Jan 9 onward
    }
    base_candles(market, candles)
    for day in WEEKDAYS[2:]:
        if day == date(2020, 1, 8):
            market.bars(day, drop_at(D(1, 8, 15, 10), 100.0))
        elif day == date(2020, 1, 9):
            market.bars(day, lambda t: (100.0, 100.0) if t < D(1, 9, 13, 30) else (106.0, 106.0))
        else:
            market.bars(day, 104.0 if day < date(2020, 1, 8) else 100.0)
    market.expiry("futures", date(2019, 12, 26)).expiry("futures", EXPIRY)
    for ts, px in {D(1, 6, 9, 16): 190.0, D(1, 17, 15, 30): 190.0, D(1, 7, 9, 16): 200.0,
                   D(1, 8, 15, 15): 196.0, D(1, 9, 9, 16): 196.0,
                   D(1, 9, 13, 35): 199.0}.items():
        market.future(ts, px, EXPIRY)
    db = market.close()
    res = one(run_engine(make_cfg(db, FUT, re_entry_mode="immediate")))
    first, second = res.rows
    assert (first.exit_ts, first.exit_reason) == (D(1, 8, 15, 15), "trailing_stop")
    assert second.direction == "SHORT"
    assert second.entry_ts == D(1, 9, 9, 15)
    assert second.initial_stop == 110.0               # open 100 + ATR 10
    assert second.final_trailing_stop == 105.0        # entry candle's low 95 + 10
    assert second.exit_ts == D(1, 9, 13, 35)          # 13:30 bar closes 106 > 105
    assert second.gross_pnl == (196.0 - 199.0) * 50


def reentry_at_exit_world(m: Market) -> str:
    """Jan 8 09:15 crosses SHORT (close 100 < SMA 103) and completes at 13:15, the same
    moment the 13:10 bar's check candle (close 100 < stop 101) ends."""
    candles = {D(1, 8, 9, 15): (106, 106, 96, 100), D(1, 8, 13, 15): (100, 105, 95, 100)}
    return base_world(m, candles=candles,
                      bars={date(2020, 1, 8): drop_at(D(1, 8, 13, 10), 100.0)},
                      futures={D(1, 8, 13, 15): 196.0, D(1, 17, 15, 30): 190.0})


def test_exit_and_cross_on_the_same_boundary_reenter_at_that_candle(market):
    res = one(run_engine(make_cfg(reentry_at_exit_world(market), FUT,
                                  re_entry_mode="immediate")))
    first, second = res.rows
    assert (first.exit_ts, first.exit_reason, first.final_trailing_stop) == (
        D(1, 8, 13, 15), "trailing_stop", 101.0)    # tested before the 13:15 ratchet
    assert (second.direction, second.entry_ts, second.entry_price) == (
        "SHORT", D(1, 8, 13, 15), 100.0)
    assert second.initial_stop == 110.0               # open 100 + ATR 10
    assert second.fill.legs[0].entry_price == 196.0


def test_strict_reset_does_not_reenter_at_the_exit_boundary(tmp_path):
    db = reentry_at_exit_world(Market(tmp_path / "m.duckdb"))
    res = one(run_engine(make_cfg(db, FUT)))
    assert [r.direction for r in res.rows] == ["LONG"]


def test_strict_reset_does_not_reenter_without_arming(market):
    db = base_world(market, bars={date(2020, 1, 8): drop_at(D(1, 8, 10, 0), 100.5)})
    res = one(run_engine(make_cfg(db, FUT)))
    assert len(res.rows) == 1


def test_direction_disabled_is_counted(market):
    db = base_world(market)
    res = one(run_engine(make_cfg(db, FUT, {"enable_long_positions": False})))
    assert res.rows == [] and res.gated_long == 1 and res.gated_short == 0


# --- look-ahead -----------------------------------------------------------------------

@pytest.mark.parametrize("entry_candle", [(103, 150, 60, 140), (103, 104, 102, 103)])
def test_entry_candle_values_do_not_change_the_entry(tmp_path, entry_candle):
    """Only the entry candle's open may influence the entry: its high, low and close
    don't exist yet at entry time."""
    ref = Market(tmp_path / "ref.duckdb")
    r0 = one(run_engine(make_cfg(base_world(ref), FUT))).rows[0]
    alt = Market(tmp_path / "alt.duckdb")
    r1 = one(run_engine(make_cfg(base_world(alt, candles={D(1, 7, 9, 15): entry_candle}),
                                 FUT))).rows[0]
    assert (r1.entry_ts, r1.entry_price, r1.initial_stop) == (r0.entry_ts, r0.entry_price,
                                                              r0.initial_stop)
    assert r1.fill.legs[0].entry_price == r0.fill.legs[0].entry_price


def test_cell_results_independent_of_other_cells(market):
    db = base_world(market, bars={date(2020, 1, 8): drop_at(D(1, 8, 10, 0), 100.5)})
    alone = one(run_engine(make_cfg(db, FUT)))
    many = run_engine(make_cfg(db, FUT, {"atr_period": [1, 20]}))
    assert [r.net_pnl for r in many[0].rows] == [r.net_pnl for r in alone.rows]
    assert many[0].rows[0].initial_stop == alone.rows[0].initial_stop


# --- stop-check candle grid (spec §4) -------------------------------------------------

@pytest.mark.parametrize("ts, interval, bounds", [
    (D(1, 8, 9, 15), 15, (555, 570)),      # 09:15–09:30
    (D(1, 8, 9, 25), 15, (555, 570)),
    (D(1, 8, 9, 30), 15, (570, 585)),
    (D(1, 8, 15, 25), 60, (915, 930)),     # 15:15–15:30: cut at market close
    (D(1, 8, 15, 25), 15, (915, 930)),
    (D(1, 8, 18, 15), 5, (1095, 1100)),    # special session after the close
    (D(1, 8, 15, 45), 60, (930, 975)),     # straddles the close: starts at 15:30
])
def test_check_candle_bounds(ts, interval, bounds):
    assert check_candle_bounds(ts, interval) == bounds


def test_check_completions_last_bar_and_last_of_date():
    from backtest_bot.data import Candles
    import numpy as np
    ts = [D(1, 8, 9, 15), D(1, 8, 9, 20), D(1, 8, 9, 30),   # 09:25 missing
          D(1, 8, 15, 15), D(1, 8, 15, 20),                  # last bar 15:20, not 15:25
          D(1, 9, 9, 15)]
    z = np.zeros(len(ts))
    out = check_completions(Candles(ts, z, z, z, z), 15)
    assert out[0] is None                                    # 09:20 is in the same candle
    assert (out[1].end, out[1].last) == (D(1, 8, 9, 30), False)  # completes without 09:25
    assert (out[2].end, out[2].last) == (D(1, 8, 9, 45), False)  # next bar is later
    assert out[3] is None
    assert (out[4].end, out[4].last) == (D(1, 8, 15, 30), True)  # ends at market close
    assert (out[5].end, out[5].last) == (D(1, 9, 9, 30), True)   # no next bar


# --- roll after force-close (spec §8) -------------------------------------------------

NEAR = date(2020, 1, 9)
ROLL = {"days_to_expiry": 2, "roll_on_force_close": True}


def roll_world(m: Market, jan8=104.0, jan9=104.0, candles=None, roll_px=205.0) -> str:
    """LONG entered Jan 7 09:15 in the Jan 9 contract (stop 101 by Jan 7's close);
    force-closed on Jan 8's last bar at 198, where the Jan 30 contract trades at roll_px."""
    base_candles(m, candles)
    for day in WEEKDAYS[2:]:
        price = {date(2020, 1, 8): jan8, date(2020, 1, 9): jan9}.get(day, 104.0)
        m.bars(day, price)
    m.expiry("futures", date(2019, 12, 26)).expiry("futures", NEAR).expiry("futures", EXPIRY)
    m.future(D(1, 7, 9, 16), 200.0, NEAR).future(D(1, 8, 15, 30), 198.0, NEAR)
    m.future(D(1, 8, 15, 30), roll_px, EXPIRY)
    m.future(D(1, 9, 9, 16), 199.0, EXPIRY).future(D(1, 9, 10, 5), 196.0, EXPIRY)
    return m.close()


def test_roll_reenters_the_next_contract_with_the_stop_carried_over(market):
    db = roll_world(market, jan9=drop_at(D(1, 9, 10, 0), 100.5))
    old, new = one(run_engine(make_cfg(db, FUT, ROLL))).rows
    assert (old.exit_ts, old.exit_reason, old.fill.expiry, old.exit_prices) == (
        D(1, 8, 15, 30), "force_close", NEAR, [198.0])
    assert old.entry_kind == "signal" and old.final_trailing_stop == 101.0
    assert (new.direction, new.entry_kind, new.entry_ts, new.entry_price) == (
        "LONG", "roll", D(1, 8, 15, 30), 104.0)
    assert new.initial_stop == 101.0 and new.final_trailing_stop == 101.0
    assert new.fill.expiry == EXPIRY and new.fill.legs[0].entry_price == 205.0
    assert (new.exit_ts, new.exit_reason, new.exit_prices) == (
        D(1, 9, 10, 5), "trailing_stop", [196.0])
    assert new.gross_pnl == (196.0 - 205.0) * 50


def test_a_signal_candle_completing_at_the_roll_ratchets_the_rolled_position(market):
    # Jan 8 13:15 candle: high 120, low 105, TR 15 → completes 15:30, at the roll: stop 105
    db = roll_world(market, candles={D(1, 8, 13, 15): (106, 120, 105, 106)})
    old, new = one(run_engine(make_cfg(db, FUT, ROLL))).rows
    assert old.final_trailing_stop == 101.0
    assert (new.initial_stop, new.final_trailing_stop) == (101.0, 105.0)
    # Jan 9 opens at 104, beyond the ratcheted stop
    assert (new.exit_ts, new.exit_reason, new.exit_prices) == (
        D(1, 9, 9, 15), "open_gap", [199.0])


def test_roll_is_skipped_when_the_price_is_beyond_the_carried_stop(market):
    db = roll_world(market, jan8=drop_at(D(1, 8, 15, 25), 100.0))
    rows = one(run_engine(make_cfg(db, FUT, ROLL))).rows
    assert [(r.exit_reason, r.entry_kind) for r in rows] == [
        ("force_close", "signal"), ("beyond_stop", "roll")]
    skip = rows[1]
    assert (skip.entry_ts, skip.entry_price, skip.initial_stop) == (D(1, 8, 15, 30), 100.0, 101.0)
    assert skip.fill is None and skip.net_pnl is None


def test_roll_is_skipped_on_insufficient_margin(market):
    db = roll_world(market, roll_px=1000.0)
    cfg = make_cfg(db, FUT, ROLL, dynamic_position_sizing=True, margin_utilization=0.05)
    rows = one(run_engine(cfg)).rows
    assert [(r.exit_reason, r.entry_kind) for r in rows] == [
        ("force_close", "signal"), ("insufficient_margin", "roll")]
    assert rows[0].lots == 4                          # 5,000 / (0.12 × 200 × 50)
    assert rows[1].lots == 0 and rows[1].fill.expiry == EXPIRY


def test_without_roll_on_force_close_the_strategy_stays_flat(market):
    db = roll_world(market, jan9=drop_at(D(1, 9, 10, 0), 100.5))
    rows = one(run_engine(make_cfg(db, FUT, {"days_to_expiry": 2}))).rows
    assert [r.exit_reason for r in rows] == ["force_close"]


def test_options_roll_reopens_the_spread_in_the_next_expiry(market):
    """The same roll as for futures: a spread force-closed on Jan 8 is re-opened at that
    bar's close in the next expiry (Jan 16), with the stop carried over."""
    base_candles(market)
    for day in WEEKDAYS[2:]:
        market.bars(day, drop_at(D(1, 9, 10, 0), 100.5) if day == date(2020, 1, 9) else 104.0)
    for e in (date(2019, 12, 26), NEAR, date(2020, 1, 16)):
        market.expiry("options", e)
    market.option(D(1, 6, 9, 16), NEAR, "PUT", 50.0, 1.0)
    market.ladder(D(1, 7, 9, 16), NEAR, "PUT", {95.0: 1.0, 100.0: 3.0, 105.0: 6.0, 110.0: 9.0})
    market.ladder(D(1, 8, 15, 30), NEAR, "PUT", {95.0: 1.0, 100.0: 2.0, 105.0: 4.0, 110.0: 8.0})
    market.ladder(D(1, 8, 15, 30), date(2020, 1, 16), "PUT",
                  {95.0: 2.0, 100.0: 4.0, 105.0: 7.0, 110.0: 10.0})
    market.ladder(D(1, 9, 10, 5), date(2020, 1, 16), "PUT",
                  {95.0: 1.0, 100.0: 3.0, 105.0: 5.0, 110.0: 9.0})
    db = market.close()
    res = one(run_engine(make_cfg(db, OPT, ROLL)))
    assert res.cell.combo_id.split("_nolsma")[0].endswith("_fcbd1_rollfc")
    old, new = res.rows
    assert (old.exit_reason, old.entry_kind, old.fill.expiry) == ("force_close", "signal", NEAR)
    assert (new.entry_kind, new.entry_ts, new.fill.expiry) == (
        "roll", D(1, 8, 15, 30), date(2020, 1, 16))
    assert new.initial_stop == old.final_trailing_stop
    assert [leg.entry_price for leg in new.fill.legs] == [7.0, 4.0]
    assert new.exit_reason == "trailing_stop"


# --- signals from the continuous futures series (spec §3) -----------------------------

def test_continuous_cell_trades_on_the_adjusted_futures_series(market):
    """No cash rows at all. A = Jan 16 at 100; B = Feb 27 at 130 (gap 30), then 140
    on Jan 10 and 139 after. The series rolls to B on Jan 8 (16 − 8) with offset −30:
    flat at 100 through the roll (raw stitching would jump +30 and signal), then 110."""
    m = market
    a, b = date(2020, 1, 16), date(2020, 2, 27)
    m.expiry("futures", a).expiry("futures", b)
    for day in WEEKDAYS[:9]:
        m.future_day(day, a, 100.0)
        m.future_day(day, b, {date(2020, 1, 10): 140.0}.get(
            day, 139.0 if day > date(2020, 1, 10) else 130.0))
    db = m.close()
    cfg = make_cfg(db, FUT, {"signal_source": "continuous_future"},
                   end_date=date(2020, 1, 14))
    res = one(run_engine(cfg))
    assert res.cell.combo_id == "tf4h_sma2_atr1_mult1_chk5m_dte7_cf8_add_fcbd1_norollfc_nolsma_xatr_masma_entrycross_bothdir"
    (r,) = res.rows
    # cross on Jan 10 09:15 (series 100 → 110, SMA 105); entry at the next candle
    assert (r.direction, r.entry_ts, r.entry_price) == ("LONG", D(1, 10, 13, 15), 110.0)
    assert r.initial_stop == 100.0                    # 110 − ATR 10
    assert r.fill.expiry == b and r.fill.legs[0].entry_price == 140.0
    # the entry candle ratchets the stop to 110; Jan 13 opens at 109 (raw 139)
    assert (r.final_trailing_stop, r.exit_ts, r.exit_reason) == (
        110.0, D(1, 13, 9, 15), "open_gap")
    assert r.exit_prices == [139.0]
