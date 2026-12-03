"""Continuous futures series (spec §3 "Signal source"): mapping, roll gaps,
adjustment, candle building, and parity with the live bot's rules."""

from __future__ import annotations

import sys
from datetime import date, datetime, time, timedelta
from pathlib import Path

import numpy as np
import pytest

from backtest_bot.continuous import (
    bucket_starts, build_candles, chain, load_continuous, mapped_expiry)
from backtest_bot.data import connect_readonly
from backtest_bot.engine import check_candle_bounds
from conftest import Market

D = lambda m, d, h=0, mi=0: datetime(2020, m, d, h, mi)  # noqa: E731
A, B, C = date(2020, 1, 16), date(2020, 2, 27), date(2020, 3, 26)


# --- mapping and adjustment ---------------------------------------------------------

def test_mapped_expiry_rolls_on_the_first_date_on_or_after_the_roll_date():
    ex = [A, B, C]
    # roll date of A = Jan 16 - 8 = Jan 8: Jan 7 is still on A, Jan 8 is on B
    assert mapped_expiry(ex, date(2020, 1, 7), 8) == A
    assert mapped_expiry(ex, date(2020, 1, 8), 8) == B
    assert mapped_expiry(ex, date(2020, 1, 20), 8) == B
    assert mapped_expiry(ex, date(2020, 3, 18), 8) is None


def test_add_chain_anchors_one_segment_and_continues_across_rolls():
    # rolls: A 100 → B 130, then B 150 → C 160; anchor on B
    adj = chain([(100.0, 130.0), (150.0, 160.0)], anchor=1, adjustment="add")
    assert adj == [(30.0, 1.0), (0.0, 1.0), (-10.0, 1.0)]
    # the old contract's last price and the new one's agree once adjusted
    assert 100.0 + adj[0][0] == 130.0 + adj[1][0]
    assert 150.0 + adj[1][0] == 160.0 + adj[2][0]


def test_ratio_chain_scales_instead():
    adj = chain([(100.0, 125.0)], anchor=0, adjustment="ratio")
    assert adj == [(0.0, 1.0), (0.0, 0.8)]
    back = chain([(100.0, 125.0)], anchor=1, adjustment="ratio")
    assert back == [(0.0, 1.25), (0.0, 1.0)]


# --- candle building ------------------------------------------------------------------

@pytest.mark.parametrize("interval", [5, 15, 60, 240, 375])
def test_bucket_starts_match_the_stop_check_grid(interval):
    minutes = np.arange(0, 24 * 60)
    want = [check_candle_bounds(datetime(2020, 1, 6) + timedelta(minutes=int(m)), interval)[0]
            for m in minutes]
    assert list(bucket_starts(minutes, interval)) == want


def _session(day: date, price=lambda k: 100.0 + k):
    """Minute-end stamps 09:16 … 15:30 with close = f(minute index)."""
    ts = [datetime.combine(day, time(9, 16)) + timedelta(minutes=k) for k in range(375)]
    return np.array(ts, dtype="datetime64[ns]"), np.array([price(k) for k in range(375)])


def test_minute_end_rows_become_start_stamped_candles():
    ts, px = _session(date(2020, 1, 6))
    c = build_candles(ts, px, 60)
    assert [t.strftime("%H:%M") for t in c.ts] == [
        "09:15", "10:15", "11:15", "12:15", "13:15", "14:15", "15:15"]
    # 09:15 candle = rows 09:16 … 10:15 (minutes 0 … 59)
    assert (c.open[0], c.high[0], c.low[0], c.close[0]) == (100.0, 159.0, 100.0, 159.0)
    # last candle 15:15–15:30: rows 15:16 … 15:30 (minutes 360 … 374)
    assert (c.open[-1], c.close[-1]) == (460.0, 474.0)


def test_4h_candles_split_at_13_15_and_end_at_15_30():
    ts, px = _session(date(2020, 1, 6), lambda k: 50.0 - abs(k - 100))
    c = build_candles(ts, px, 240)
    assert [t.strftime("%H:%M") for t in c.ts] == ["09:15", "13:15"]
    assert (c.high[0], c.low[0]) == (50.0, 50.0 - 139)     # the peak at minute 100
    assert c.close[1] == 50.0 - 274


def test_a_date_without_rows_has_no_candles():
    t1, p1 = _session(date(2020, 1, 6))
    t2, p2 = _session(date(2020, 1, 8))
    c = build_candles(np.concatenate([t1, t2]), np.concatenate([p1, p2]), 240)
    assert sorted({t.date() for t in c.ts}) == [date(2020, 1, 6), date(2020, 1, 8)]


# --- the loader on a fixture database -------------------------------------------------

DAYS = [date(2020, 1, d) for d in (2, 3, 6, 7, 8, 9, 10)]


def _world(m: Market, b_prices=None, skip_b=()) -> str:
    """A = Jan 16 at 100, B = Feb 27 at 130 (gap 30), C = Mar 26 at 140."""
    for e in (A, B, C):
        m.expiry("futures", e)
    for d in DAYS:
        m.future_day(d, A, 100.0)
        if d not in skip_b:
            m.future_day(d, B, (b_prices or {}).get(d, 130.0))
        m.future_day(d, C, 140.0)
    return m.close()


def test_loader_rolls_and_adjusts_from_the_anchor(market):
    con = connect_readonly(_world(market))
    s = load_continuous(con, "NIFTY", "4h", date(2020, 1, 6), date(2020, 1, 10), 3, 8, "add")
    assert [(r.session, r.expiry, r.offset) for r in s.rolls] == [
        (date(2020, 1, 2), A, 0.0), (date(2020, 1, 8), B, -30.0)]
    assert (s.rolls[1].old_close, s.rolls[1].new_close, s.rolls[1].late) == (100.0, 130.0, False)
    # the series is flat at 100 across the roll: no fake jump
    assert set(s.candles.close) == {100.0}
    # warm-up: 3 candles need 2 sessions + 2 spare before Jan 6
    assert s.candles.ts[0] == D(1, 2, 9, 15)
    # 5m bars only from start_date
    assert s.bars.ts[0] == D(1, 6, 9, 15) and s.bars.ts[-1] == D(1, 10, 15, 25)
    assert s.notes == []


def test_anchor_after_a_roll_back_adjusts_the_warm_up(market):
    con = connect_readonly(_world(market))
    s = load_continuous(con, "NIFTY", "4h", date(2020, 1, 8), date(2020, 1, 10), 3, 8, "add")
    assert [r.offset for r in s.rolls] == [30.0, 0.0]
    assert set(s.candles.close) == {130.0}


def test_ratio_adjustment(market):
    con = connect_readonly(_world(market))
    s = load_continuous(con, "NIFTY", "4h", date(2020, 1, 6), date(2020, 1, 10), 3, 8, "ratio")
    assert s.rolls[1].factor == pytest.approx(100.0 / 130.0)
    assert np.allclose(s.candles.close, 100.0)


def test_missing_new_contract_session_uses_its_last_earlier_close(market):
    # B has no rows on Jan 7 (the session before the roll): its Jan 6 close is used
    con = connect_readonly(_world(market, b_prices={date(2020, 1, 6): 128.0},
                                  skip_b={date(2020, 1, 7)}))
    s = load_continuous(con, "NIFTY", "4h", date(2020, 1, 6), date(2020, 1, 10), 3, 8, "add")
    assert (s.rolls[1].new_close, s.rolls[1].late, s.rolls[1].offset) == (128.0, True, -28.0)
    assert any("none on 2020-01-07" in n for n in s.notes)


def test_mapped_contract_without_rows_leaves_the_session_out(market):
    con = connect_readonly(_world(market, skip_b={date(2020, 1, 9)}))
    s = load_continuous(con, "NIFTY", "4h", date(2020, 1, 6), date(2020, 1, 10), 3, 8, "add")
    assert date(2020, 1, 9) not in {t.date() for t in s.candles.ts}
    assert any("2020-01-09" in n and "no rows" in n for n in s.notes)


# --- parity with trading-bot-v4 -----------------------------------------------------

BOT = Path(__file__).resolve().parents[2] / "trading-bot-v4"


@pytest.fixture
def bot():
    if not (BOT / "bot" / "domain" / "candles.py").exists():
        pytest.skip("trading-bot-v4 is not next to this repo")
    sys.path.insert(0, str(BOT))
    try:
        from bot.domain import candles, continuous
        from bot.domain.hours import MarketHours
        from bot.domain.models import Bar
    except ImportError as e:  # pragma: no cover
        pytest.skip(f"trading-bot-v4 not importable: {e}")
    finally:
        sys.path.remove(str(BOT))
    return candles, continuous, MarketHours, Bar


@pytest.mark.parametrize("interval", [5, 60, 240])
def test_candles_match_the_bot_builder(bot, interval):
    candles, _, MarketHours, Bar = bot
    day = date(2020, 1, 6)
    rng = np.random.default_rng(interval)
    ts, px = _session(day, lambda k: 0.0)
    px = np.round(100 + np.cumsum(rng.normal(0, 1, len(px))), 2)
    keep = rng.random(len(px)) > 0.1                      # some missing minutes
    ts, px = ts[keep], px[keep]
    bars = [Bar(t.astype("datetime64[s]").item() - timedelta(minutes=1), p, p, p, p)
            for t, p in zip(ts, px)]
    want = candles.build_day(day, bars, interval, MarketHours(9 * 60 + 15, 15 * 60 + 30))
    got = build_candles(ts, px, interval)
    assert [c.start for c in want] == got.ts
    assert [(c.open, c.high, c.low, c.close) for c in want] == list(
        zip(got.open, got.high, got.low, got.close))


def test_mapping_matches_the_bot(bot):
    _, cont, _, _ = bot

    class K:  # the bot's Contract needs only these here
        def __init__(self, e):
            self.expiry, self.tradingsymbol = e, str(e)

    ex = [A, B, C]
    for d in (date(2020, 1, 1) + timedelta(days=k) for k in range(80)):
        mine = mapped_expiry(ex, d, 8)
        theirs = cont.mapped_contract([K(e) for e in ex], d, 8)
        assert mine == (theirs.expiry if theirs else None)
