"""Point lookups in data.py: the LIMIT-free queries and the memo cache keep the
answers of the original `ORDER BY ts LIMIT 1` form."""

from __future__ import annotations

from datetime import date, datetime, timedelta

import pytest

from backtest_bot import data

EXP = date(2024, 1, 25)
T0 = datetime(2024, 1, 10, 10, 15)


@pytest.fixture
def con(market):
    (market.option(T0, EXP, "PUT", 100.0, 5.0)
           .option(T0 + timedelta(minutes=1), EXP, "PUT", 100.0, 6.0)
           .option(T0, EXP, "PUT", 110.0, None)                      # first row NULL ...
           .option(T0 + timedelta(minutes=1), EXP, "PUT", 110.0, 7.0)  # ... later row not
           .option(T0 + timedelta(minutes=1), EXP, "PUT", 120.0, 8.0)  # only the later minute
           .future(T0, 21000.0, EXP).future(T0 + timedelta(minutes=1), 21001.0, EXP)
           .future(T0 + timedelta(minutes=5), None, EXP))
    c = data.connect_readonly(market.close())
    data.clear_lookup_cache()
    yield c
    c.close()


def reference_first(con, table: str, extra: str, params: list, ts, lookahead: int):
    """The original query form, ORDER BY ts LIMIT 1, applied to the same window."""
    row = con.execute(
        f'SELECT ts, "close" FROM {table} WHERE symbol = ? AND expiry = ? {extra} '
        'AND ts >= ? AND ts <= ? ORDER BY ts LIMIT 1',
        ["NIFTY", EXP, *params, ts, ts + timedelta(minutes=lookahead)]).fetchone()
    return None if row is None or row[1] is None else data.Price(row[0], float(row[1]))


@pytest.mark.parametrize("strike", [100.0, 110.0, 120.0, 130.0])
@pytest.mark.parametrize("lookahead", [0, 1, 2])
def test_option_price_matches_limit_form(con, strike, lookahead):
    got = data.option_price(con, "NIFTY", EXP, "PUT", strike, T0, lookahead)
    want = reference_first(con, "options", "AND option_type = ? AND strike = ?",
                           ["PUT", strike], T0, lookahead)
    assert got == want


def test_null_first_row_is_none_not_the_next_row(con):
    assert data.option_price(con, "NIFTY", EXP, "PUT", 110.0, T0, 1) is None


@pytest.mark.parametrize("offset,lookahead", [(0, 0), (0, 1), (2, 1), (5, 0), (5, 1), (9, 3)])
def test_future_price_matches_limit_form(con, offset, lookahead):
    ts = T0 + timedelta(minutes=offset)
    assert (data.future_price(con, "NIFTY", EXP, ts, lookahead)
            == reference_first(con, "futures", "", [], ts, lookahead))


def test_cache_returns_same_answer_and_serves_repeats_without_the_db(con):
    first = data.option_price(con, "NIFTY", EXP, "PUT", 100.0, T0, 1)
    miss = data.option_price(con, "NIFTY", EXP, "PUT", 130.0, T0, 1)
    assert first == data.Price(T0, 5.0) and miss is None
    con.close()   # a repeat can only be answered from the cache now
    assert data.option_price(con, "NIFTY", EXP, "PUT", 100.0, T0, 1) == first
    assert data.option_price(con, "NIFTY", EXP, "PUT", 130.0, T0, 1) is None


def test_strikes_at_is_a_fresh_list_each_call(con):
    a = data.strikes_at(con, "NIFTY", EXP, "PUT", T0 + timedelta(minutes=1))
    assert a == [100.0, 110.0, 120.0]
    a.append(999.0)
    assert data.strikes_at(con, "NIFTY", EXP, "PUT", T0 + timedelta(minutes=1)) == [
        100.0, 110.0, 120.0]


def test_clear_lookup_cache_forgets_answers(con):
    data.option_price(con, "NIFTY", EXP, "PUT", 100.0, T0, 1)
    data.clear_lookup_cache()
    assert data._cache == {}
