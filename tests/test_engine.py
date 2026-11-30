"""End-to-end engine scenarios on a hand-built market (spec §3–§8, §7c).

The base world (sma_period 2, atr_period 1, atr_multiplier 1, warm-up 3):

4h candles use open = close unless given, high = max(o,c)+5, low = min(o,c)-5,
so every true range is 10 and ATR(1) = 10 while |Δclose| ≤ 5.

  Jan 2 13:15, Jan 3 09:15/13:15   close 100   warm-up (SMA ties: no side yet)
  Jan 6 09:15  close  97   SMA 98.5  → below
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
    closes = {D(1, 2, 13, 15): 100, D(1, 3, 9, 15): 100, D(1, 3, 13, 15): 100,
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
    expected = trade_costs("futures", [(200.0, 50, "buy"), (195.0, 50, "sell")])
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
    assert (r.exit_ts, r.exit_reason) == (D(1, 8, 9, 15), "trailing_stop")
    assert r.exit_prices == [196.0]
    assert r.gross_pnl == (196.0 - 200.0) * 50


def test_first_bar_close_is_not_checked(market):
    # The 09:15 bar closes at 100 (< stop) but only its open counts; 09:20 closes 100 → exit 09:25.
    db = base_world(market, bars={date(2020, 1, 8): drop_at(D(1, 8, 9, 15), 100.0)},
                    futures={D(1, 8, 9, 25): 197.0})
    r = one(run_engine(make_cfg(db, FUT))).rows[0]
    assert r.exit_ts == D(1, 8, 9, 25)


def test_intraday_gap_counts_and_checks_open(market):
    missing = {time(10, 0), time(10, 5), time(10, 10), time(10, 15), time(10, 20), time(10, 25)}
    def f(t):
        return (104.0, 104.0) if t < D(1, 8, 10, 30) else (100.0, 104.0)
    db = base_world(market, bars={date(2020, 1, 8): (f, missing)},
                    futures={D(1, 8, 10, 30): 194.0})
    r = one(run_engine(make_cfg(db, FUT))).rows[0]
    # 09:55 → 10:30 is 35 minutes > 15: one gap, 30 missing minutes; the 10:30 open (100) breaches.
    assert (r.data_gap_count, r.total_gap_minutes) == (1, 30)
    assert (r.exit_ts, r.exit_prices) == (D(1, 8, 10, 30), [194.0])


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
    assert r.costs == trade_costs("spot", [(103.0, 10, "buy"), (100.5, 10, "sell")])


def test_spot_open_at_end_has_no_row(market):
    db = base_world(market, kind="spot")
    res = one(run_engine(make_cfg(db, SPOT)))
    assert res.rows == [] and res.open_at_end == 1


# --- options ------------------------------------------------------------------------

def options_world(m: Market, ladder: dict) -> str:
    base_candles(m)
    for day in WEEKDAYS[2:]:
        m.bars(day, drop_at(D(1, 8, 10, 0), 100.5) if day == date(2020, 1, 8) else 104.0)
    m.expiry("options", date(2019, 12, 26)).expiry("options", date(2020, 1, 16))
    m.expiry("options", EXPIRY)
    m.option(D(1, 6, 9, 16), EXPIRY, "PUT", 50.0, 1.0)
    m.option(D(1, 17, 15, 30), EXPIRY, "PUT", 50.0, 1.0)
    m.ladder(D(1, 7, 9, 16), date(2020, 1, 16), "PUT", ladder)
    m.ladder(D(1, 8, 10, 5), date(2020, 1, 16), "PUT",
             {95.0: 2.0, 100.0: 4.0, 105.0: 8.0, 110.0: 11.0})
    return m.close()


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
    assert r.costs == trade_costs("options", [(6.0, 50, "sell"), (3.0, 50, "buy"),
                                              (8.0, 50, "buy"), (4.0, 50, "sell")])


def test_options_null_close_strike_is_not_a_candidate(market):
    db = options_world(market, {95.0: 1.0, 100.0: 3.0, 105.0: None, 110.0: 9.0})
    r = one(run_engine(make_cfg(db, OPT))).rows[0]
    assert [leg.strike for leg in r.fill.legs] == [100.0, 95.0]


def test_options_not_enough_hedge_strikes(market):
    db = options_world(market, {105.0: 6.0, 110.0: 9.0})
    r = one(run_engine(make_cfg(db, OPT))).rows[0]
    assert r.exit_reason == "no_data_entry"


# --- re-entry timing (CHANGE 7) -------------------------------------------------------

def test_immediate_reentry_opens_on_its_real_entry_bar(market):
    """Exit on Jan 8's last bar (15:30) while Jan 8 13:15 crossed SHORT. The SHORT
    must open on Jan 9 09:15 and its entry candle must feed the trailing stop."""
    candles = {
        D(1, 8, 13, 15): (103, 108, 98, 103),   # SMA (106+103)/2 = 104.5 → SHORT cross, ATR 10
        **{datetime.combine(d, time(h, 15)): (100, 105, 95, 100)
           for d in WEEKDAYS[5:] for h in (9, 13)},  # Jan 9 onward
    }
    base_candles(market, candles)
    for day in WEEKDAYS[2:]:
        if day == date(2020, 1, 8):
            market.bars(day, drop_at(D(1, 8, 15, 25), 100.0))
        elif day == date(2020, 1, 9):
            market.bars(day, lambda t: (100.0, 100.0) if t < D(1, 9, 13, 30) else (106.0, 106.0))
        else:
            market.bars(day, 104.0 if day < date(2020, 1, 8) else 100.0)
    market.expiry("futures", date(2019, 12, 26)).expiry("futures", EXPIRY)
    for ts, px in {D(1, 6, 9, 16): 190.0, D(1, 17, 15, 30): 190.0, D(1, 7, 9, 16): 200.0,
                   D(1, 8, 15, 30): 196.0, D(1, 9, 9, 16): 196.0,
                   D(1, 9, 13, 35): 199.0}.items():
        market.future(ts, px, EXPIRY)
    db = market.close()
    res = one(run_engine(make_cfg(db, FUT, re_entry_mode="immediate")))
    first, second = res.rows
    assert (first.exit_ts, first.exit_reason) == (D(1, 8, 15, 30), "trailing_stop")
    assert second.direction == "SHORT"
    assert second.entry_ts == D(1, 9, 9, 15)
    assert second.initial_stop == 110.0               # open 100 + ATR 10
    assert second.final_trailing_stop == 105.0        # entry candle's low 95 + 10
    assert second.exit_ts == D(1, 9, 13, 35)          # 13:30 bar closes 106 > 105
    assert second.gross_pnl == (196.0 - 199.0) * 50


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
