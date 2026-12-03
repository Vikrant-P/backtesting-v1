"""Shared test infrastructure: a synthetic DuckDB market builder and config helpers.

No test needs the real database. Tests populate a writable fixture DB, close it,
and the engine opens it read-only.
"""

from __future__ import annotations

import copy
from datetime import date, datetime, time, timedelta
from pathlib import Path

import duckdb
import pytest
import yaml

from backtest_bot.config import expand_grid, parse_config
from backtest_bot.data import connect_readonly
from backtest_bot.sweep import run_sweep

def five_minute_times(day: date) -> list[datetime]:
    """09:15 … 15:25, the NSE 5m grid."""
    start = datetime.combine(day, time(9, 15))
    return [start + timedelta(minutes=5 * k) for k in range(75)]


def build_fixture_db(path) -> duckdb.DuckDBPyConnection:
    con = duckdb.connect(str(path))
    con.execute('''CREATE TABLE cash (
        symbol VARCHAR, timeframe VARCHAR, ts TIMESTAMP,
        open DOUBLE, high DOUBLE, low DOUBLE, "close" DOUBLE NOT NULL,
        volume DOUBLE, vix_close DOUBLE, PRIMARY KEY (symbol, timeframe, ts))''')
    con.execute('''CREATE TABLE options (
        symbol VARCHAR, ts TIMESTAMP, expiry DATE,
        option_type ENUM('CALL','PUT'), strike DOUBLE, "close" DOUBLE, oi BIGINT)''')
    con.execute('''CREATE TABLE futures (
        symbol VARCHAR, ts TIMESTAMP, expiry DATE, "close" DOUBLE, implied_future DOUBLE)''')
    con.execute('CREATE TABLE option_expiries (symbol VARCHAR, expiry DATE)')
    con.execute('CREATE TABLE future_expiries (symbol VARCHAR, expiry DATE)')
    return con


class Market:
    """Fluent fixture-DB builder. Call close() before the engine opens the file."""

    def __init__(self, path: Path, symbol: str = "NIFTY"):
        self.path = path
        self.symbol = symbol
        self.con = build_fixture_db(path)

    def candle(self, ts: datetime, o: float, h: float, l: float, c: float,
               tf: str = "4h") -> "Market":
        self.con.execute(
            'INSERT INTO cash VALUES (?, ?, ?, ?, ?, ?, ?, 0, NULL)',
            [self.symbol, tf, ts, o, h, l, c])
        return self

    def flat_candle(self, ts: datetime, c: float, o: float | None = None,
                    tf: str = "4h") -> "Market":
        """open o (default c), high max(o,c)+5, low min(o,c)-5."""
        o = c if o is None else o
        return self.candle(ts, o, max(o, c) + 5, min(o, c) - 5, c, tf)

    def bars(self, day: date, price, skip: set[time] | frozenset = frozenset()) -> "Market":
        """A full 5m session. `price` is a number or f(ts) -> (open, close)."""
        rows = []
        for ts in five_minute_times(day):
            if ts.time() in skip:
                continue
            o, c = (price, price) if isinstance(price, (int, float)) else price(ts)
            rows.append([self.symbol, "5m", ts, o, max(o, c), min(o, c), c])
        self.con.executemany(
            'INSERT INTO cash VALUES (?, ?, ?, ?, ?, ?, ?, 0, NULL)', rows)
        return self

    def future(self, ts: datetime, close: float | None, expiry: date) -> "Market":
        self.con.execute('INSERT INTO futures VALUES (?, ?, ?, ?, NULL)',
                         [self.symbol, ts, expiry, close])
        return self

    def future_day(self, day: date, expiry: date, price) -> "Market":
        """A full session of futures minute rows, stamped 09:16 … 15:30 (minute ends).
        `price` is a number or f(ts) -> close."""
        start = datetime.combine(day, time(9, 16))
        ts = [start + timedelta(minutes=k) for k in range(375)]
        px = [price if isinstance(price, (int, float)) else price(t) for t in ts]
        import pandas as pd
        df = pd.DataFrame({"symbol": self.symbol, "ts": ts, "expiry": expiry,
                           "close": px, "implied_future": None})
        self.con.execute("INSERT INTO futures SELECT * FROM df")
        return self

    def option(self, ts: datetime, expiry: date, option_type: str, strike: float,
               close: float | None) -> "Market":
        self.con.execute('INSERT INTO options VALUES (?, ?, ?, ?, ?, ?, 0)',
                         [self.symbol, ts, expiry, option_type, strike, close])
        return self

    def ladder(self, ts: datetime, expiry: date, option_type: str,
               prices: dict[float, float | None]) -> "Market":
        for strike, close in prices.items():
            self.option(ts, expiry, option_type, strike, close)
        return self

    def expiry(self, kind: str, d: date) -> "Market":
        table = "option_expiries" if kind == "options" else "future_expiries"
        self.con.execute(f'INSERT INTO {table} VALUES (?, ?)', [self.symbol, d])
        return self

    def close(self) -> str:
        self.con.close()
        return str(self.path)


BASE_CONFIG: dict = {
    "database_path": "FIXTURE_DB",
    "start_date": date(2020, 1, 6),
    "end_date": date(2020, 1, 17),
    "data_lookahead": 1,
    "max_data_gap_minutes": 15,
    "cost_model_enabled": True,
    "instrument_list": [{
        "symbol": "NIFTY", "instrument_type": "futures", "starting_capital": 100000.0,
        "lot_size": 1, "contract_multiplier": 50, "margin_pct": 0.12,
    }],
    "parameters": {
        "timeframe": "4h", "sma_period": 2, "atr_period": 1, "atr_multiplier": 1.0,
        "days_to_expiry": 7, "hedge_strikes_away": 1,
        "force_close_before_days_remain_expiry": 1,
    },
}


def make_cfg(db: str | None = None, instrument: dict | None = None,
             parameters: dict | None = None, **top) -> dict:
    cfg = copy.deepcopy(BASE_CONFIG)
    if db is not None:
        cfg["database_path"] = db
    if instrument is not None:
        cfg["instrument_list"] = [instrument]
    if parameters:
        cfg["parameters"].update(parameters)
    cfg.update(top)
    return cfg


def write_yaml(path: Path, cfg: dict) -> Path:
    path.write_text(yaml.safe_dump(cfg, sort_keys=False))
    return path


def run_engine(cfg_dict: dict):
    """Validate a config dict and run every cell in-process; returns CellResults."""
    cfg = parse_config(cfg_dict)
    cells = expand_grid(cfg)
    con = connect_readonly(cfg.database_path)
    try:
        return run_sweep(con, cfg, cells)
    finally:
        con.close()


@pytest.fixture
def market(tmp_path) -> Market:
    return Market(tmp_path / "market.duckdb")
