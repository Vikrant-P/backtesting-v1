"""Read-only DuckDB access. All SQL lives here (spec §2).

Every config-sourced value is bound with `?`; table names come only from the
fixed literals below. `open`/`high`/`low`/`close` are always quoted.
"""

from __future__ import annotations

import functools
import threading
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta

import duckdb
import numpy as np
import pandas as pd

from backtest_bot.config import ConfigError

BREACH_TIMEFRAME = "5m"
DERIVATIVE_TABLES = {"options": "options", "futures": "futures"}
EXPIRY_TABLES = {"options": "option_expiries", "futures": "future_expiries"}
# Which derivative tables each instrument type trades (startup validation, §2).
CONTRACT_KINDS = {"options": ("options",), "futures": ("futures",), "spot": (),
                  "futures_hedged": ("futures", "options")}


def connect_readonly(database_path: str) -> duckdb.DuckDBPyConnection:
    """Open the database read-only; a missing/locked file is a config problem (exit 2)."""
    try:
        return duckdb.connect(database_path, read_only=True)
    except duckdb.IOException as e:
        msg = str(e)
        if "does not exist" in msg or "No such file" in msg:
            cause = "database does not exist"
        elif "lock" in msg.lower():
            cause = "database is locked by another process"
        else:
            cause = msg
        raise ConfigError(f"cannot open database {database_path!r}: {cause}") from e


# ---------------------------------------------------------------------------
# Lookup cache
# ---------------------------------------------------------------------------
# The database is opened read-only, so a lookup's answer never changes during a
# run. Cells of a sweep repeat the same contract/minute lookups, so the point
# lookups below are memoised across cells and threads. The key leaves out the
# connection. `None` answers are cached too. A full cache is simply emptied.

_CACHE_MAX = 2_000_000
_cache: dict = {}
_cache_lock = threading.Lock()


def clear_lookup_cache() -> None:
    with _cache_lock:
        _cache.clear()


def _memoised(fn):
    @functools.wraps(fn)
    def wrapper(con, *args):
        key = (fn.__name__, args)
        try:
            return _cache[key]
        except KeyError:
            pass
        value = fn(con, *args)
        with _cache_lock:
            if len(_cache) >= _CACHE_MAX:
                _cache.clear()
            _cache[key] = value
        return value
    return wrapper


def _day_start(d: date) -> datetime:
    return datetime.combine(d, time.min)


def _end_exclusive(end_date: date) -> datetime:
    """Upper bound that includes the whole end_date trading day."""
    return _day_start(end_date) + timedelta(days=1)


# ---------------------------------------------------------------------------
# Candle series
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class Candles:
    """A cash candle series as plain arrays (ts as python datetimes)."""

    ts: list[datetime]
    open: np.ndarray
    high: np.ndarray
    low: np.ndarray
    close: np.ndarray

    def __len__(self) -> int:
        return len(self.ts)

    @classmethod
    def from_frame(cls, df: pd.DataFrame) -> "Candles":
        return cls(
            ts=[t.to_pydatetime() for t in df["ts"]],
            open=df["open"].to_numpy(dtype=float),
            high=df["high"].to_numpy(dtype=float),
            low=df["low"].to_numpy(dtype=float),
            close=df["close"].to_numpy(dtype=float),
        )

    def tail_from(self, start: int) -> "Candles":
        return Candles(self.ts[start:], self.open[start:], self.high[start:],
                       self.low[start:], self.close[start:])


def _query_candles(con, symbol: str, timeframe: str, lo: datetime | None,
                   hi: datetime) -> Candles:
    sql = ('SELECT ts, "open", "high", "low", "close" FROM cash '
           'WHERE symbol = ? AND timeframe = ? AND ts < ?')
    params: list = [symbol, timeframe, hi]
    if lo is not None:
        sql += ' AND ts >= ?'
        params.append(lo)
    sql += ' ORDER BY ts'
    return Candles.from_frame(con.execute(sql, params).df())


def count_before(con, symbol: str, timeframe: str, start_date: date) -> int:
    """Candles strictly before start_date (warm-up history available)."""
    return con.execute(
        'SELECT count(*) FROM cash WHERE symbol = ? AND timeframe = ? AND ts < ?',
        [symbol, timeframe, _day_start(start_date)]).fetchone()[0]


def load_signal_candles(con, symbol: str, timeframe: str, start_date: date,
                        end_date: date, warmup: int) -> Candles:
    """`warmup` candles strictly before start_date (or every earlier candle when
    fewer exist), then every candle through end_date inclusive."""
    if warmup <= 0:
        lo = _day_start(start_date)
    else:
        row = con.execute(
            'SELECT ts FROM cash WHERE symbol = ? AND timeframe = ? AND ts < ? '
            'ORDER BY ts DESC LIMIT 1 OFFSET ?',
            [symbol, timeframe, _day_start(start_date), warmup - 1]).fetchone()
        lo = row[0] if row is not None else None  # None: start at the first candle
    return _query_candles(con, symbol, timeframe, lo, _end_exclusive(end_date))


def slice_warmup(candles: Candles, start_date: date, warmup: int) -> Candles:
    """Trim a series loaded with a larger warm-up down to `warmup` pre-start candles."""
    start = _day_start(start_date)
    n_before = sum(1 for t in candles.ts if t < start)
    return candles.tail_from(max(0, n_before - warmup))


def load_breach_bars(con, symbol: str, start_date: date, end_date: date) -> Candles:
    """5m bars start_date..end_date inclusive. No warm-up (price checks only)."""
    return _query_candles(con, symbol, BREACH_TIMEFRAME, _day_start(start_date),
                          _end_exclusive(end_date))


# ---------------------------------------------------------------------------
# Coverage (startup validation)
# ---------------------------------------------------------------------------

def timeframes_available(con, symbol: str) -> list[str]:
    rows = con.execute(
        "SELECT DISTINCT timeframe FROM cash WHERE symbol = ? ORDER BY 1",
        [symbol]).fetchall()
    return [r[0] for r in rows]


def cash_bounds(con, symbol: str, timeframe: str):
    return con.execute(
        'SELECT min(ts), max(ts), count(*) FROM cash WHERE symbol = ? AND timeframe = ?',
        [symbol, timeframe]).fetchone()


def derivative_bounds(con, instrument_type: str, symbol: str):
    table = DERIVATIVE_TABLES[instrument_type]
    return con.execute(
        f'SELECT min(ts), max(ts), count(*) FROM {table} WHERE symbol = ?',
        [symbol]).fetchone()


def expiry_bounds(con, instrument_type: str, symbol: str):
    table = EXPIRY_TABLES[instrument_type]
    return con.execute(
        f'SELECT min(expiry), max(expiry), count(*) FROM {table} WHERE symbol = ?',
        [symbol]).fetchone()


# ---------------------------------------------------------------------------
# Contract selection and price lookups (spec §2 data_lookahead, §6, §7)
# ---------------------------------------------------------------------------

@_memoised
def nearest_expiry(con, instrument_type: str, symbol: str, from_date: date,
                   min_days: int) -> date | None:
    """Nearest expiry at least `min_days` calendar days after `from_date`."""
    table = EXPIRY_TABLES[instrument_type]
    row = con.execute(
        f'SELECT min(expiry) FROM {table} WHERE symbol = ? AND expiry >= ?',
        [symbol, from_date + timedelta(days=min_days)]).fetchone()
    return row[0] if row is not None else None


@dataclass(frozen=True)
class Price:
    ts: datetime  # the matched minute
    price: float


def _first_row(con, sql: str, params: list) -> Price | None:
    # Point lookups ORDER BY ts with no LIMIT: with `LIMIT 1` DuckDB plans a TopN
    # that stops pruning on the large options table (about 30x slower). Their
    # windows are at most `data_lookahead` + 1 minutes wide, so fetchone() on the
    # ordered result reads the same first row.
    row = con.execute(sql, params).fetchone()
    if row is None or row[1] is None:
        return None  # no row in the window, or the first row has a NULL close
    return Price(row[0], float(row[1]))


@_memoised
def option_price(con, symbol: str, expiry: date, option_type: str, strike: float,
                 ts: datetime, lookahead: int) -> Price | None:
    return _first_row(
        con,
        'SELECT ts, "close" FROM options WHERE symbol = ? AND expiry = ? '
        'AND option_type = ? AND strike = ? AND ts >= ? AND ts <= ? ORDER BY ts',
        [symbol, expiry, option_type, strike, ts, ts + timedelta(minutes=lookahead)])


@_memoised
def future_price(con, symbol: str, expiry: date, ts: datetime,
                 lookahead: int) -> Price | None:
    return _first_row(
        con,
        'SELECT ts, "close" FROM futures WHERE symbol = ? AND expiry = ? '
        'AND ts >= ? AND ts <= ? ORDER BY ts',
        [symbol, expiry, ts, ts + timedelta(minutes=lookahead)])


@_memoised
def option_anchor(con, symbol: str, expiry: date, option_type: str,
                  ts: datetime, lookahead: int) -> datetime | None:
    """Earliest minute in [ts, ts+lookahead] with any non-NULL close for the chain."""
    row = con.execute(
        'SELECT min(ts) FROM options WHERE symbol = ? AND expiry = ? AND option_type = ? '
        'AND ts >= ? AND ts <= ? AND "close" IS NOT NULL',
        [symbol, expiry, option_type, ts, ts + timedelta(minutes=lookahead)]).fetchone()
    return row[0] if row is not None else None


def strikes_at(con, symbol: str, expiry: date, option_type: str,
               ts: datetime) -> list[float]:
    """Sorted distinct strikes with a non-NULL close at exactly `ts`."""
    return list(_strikes_at(con, symbol, expiry, option_type, ts))


@_memoised
def _strikes_at(con, symbol: str, expiry: date, option_type: str,
                ts: datetime) -> tuple[float, ...]:
    rows = con.execute(
        'SELECT DISTINCT strike FROM options WHERE symbol = ? AND expiry = ? '
        'AND option_type = ? AND ts = ? AND "close" IS NOT NULL AND strike IS NOT NULL',
        [symbol, expiry, option_type, ts]).fetchall()
    return tuple(sorted(float(r[0]) for r in rows))


# --- price series for intra-trade marks (spec §12 "Mark-to-market drawdown") ---

def _series(con, sql: str, params: list) -> tuple[list[datetime], list[float]]:
    rows = con.execute(sql, params).fetchall()
    return [r[0] for r in rows], [float(r[1]) for r in rows]


def option_series(con, symbol: str, expiry: date, option_type: str, strike: float,
                  lo: datetime, hi: datetime) -> tuple[list[datetime], list[float]]:
    """Non-NULL minute closes of one option contract with lo <= ts < hi, in ts order."""
    return _series(
        con,
        'SELECT ts, "close" FROM options WHERE symbol = ? AND expiry = ? '
        'AND option_type = ? AND strike = ? AND ts >= ? AND ts < ? '
        'AND "close" IS NOT NULL ORDER BY ts',
        [symbol, expiry, option_type, strike, lo, hi])


def future_series(con, symbol: str, expiry: date, lo: datetime,
                  hi: datetime) -> tuple[list[datetime], list[float]]:
    """Non-NULL minute closes of one futures contract with lo <= ts < hi, in ts order."""
    return _series(
        con,
        'SELECT ts, "close" FROM futures WHERE symbol = ? AND expiry = ? '
        'AND ts >= ? AND ts < ? AND "close" IS NOT NULL ORDER BY ts',
        [symbol, expiry, lo, hi])


# --- continuous futures series (spec §3 "Signal source") ---------------------------

def future_expiry_list(con, symbol: str) -> list[date]:
    """Every listed futures expiry, ascending."""
    rows = con.execute('SELECT DISTINCT expiry FROM future_expiries WHERE symbol = ? '
                       'AND expiry IS NOT NULL ORDER BY expiry', [symbol]).fetchall()
    return [r[0] for r in rows]


def future_session_floor(con, symbol: str, before: date, sessions: int) -> date | None:
    """The earliest of the last `sessions` futures dates strictly before `before`
    (the first futures date when fewer exist); None when there is none."""
    row = con.execute(
        'SELECT min(d) FROM (SELECT DISTINCT CAST(ts AS DATE) AS d FROM futures '
        'WHERE symbol = ? AND ts < ? ORDER BY d DESC LIMIT ?)',
        [symbol, _day_start(before), sessions]).fetchone()
    return row[0] if row is not None else None


def future_sessions(con, symbol: str, lo: date, hi: date) -> list[date]:
    """Dates lo..hi inclusive with any futures row for the symbol, ascending.

    `ts` is the minute's end, so a session's rows run 09:16–15:30 on its own date."""
    rows = con.execute(
        'SELECT DISTINCT CAST(ts AS DATE) AS d FROM futures WHERE symbol = ? '
        'AND ts >= ? AND ts < ? ORDER BY d',
        [symbol, _day_start(lo), _end_exclusive(hi)]).fetchall()
    return [r[0] for r in rows]


def future_last_close(con, symbol: str, expiry: date, at_or_before: datetime) -> Price | None:
    """The last non-NULL close of one contract at or before a time."""
    return _first_row(
        con,
        'SELECT ts, "close" FROM futures WHERE symbol = ? AND expiry = ? AND ts <= ? '
        'AND "close" IS NOT NULL ORDER BY ts DESC LIMIT 1',
        [symbol, expiry, at_or_before])


def future_minutes(con, symbol: str, expiry: date, lo: date,
                   hi: date) -> tuple[np.ndarray, np.ndarray]:
    """Non-NULL minute rows of one contract on dates lo..hi inclusive: (ts as
    datetime64[ns] minute ends, close), in ts order."""
    df = con.execute(
        'SELECT ts, "close" FROM futures WHERE symbol = ? AND expiry = ? AND ts >= ? '
        'AND ts < ? AND "close" IS NOT NULL ORDER BY ts',
        [symbol, expiry, _day_start(lo), _end_exclusive(hi)]).df()
    return (df["ts"].to_numpy(dtype="datetime64[ns]"),
            df["close"].to_numpy(dtype=float))
