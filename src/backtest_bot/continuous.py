"""Continuous futures series (spec §3 "Signal source"): the live bot's DATA-10 / D24.

The futures contracts are stitched into one series with a calendar roll: on a
session date the series uses the nearest expiry whose roll date (expiry −
roll_days calendar days) is after that date. At each roll the new contract is
shifted (`add`) or scaled (`ratio`) so the series continues from the old
contract's last close of the previous session. The contract mapped on
start_date is the anchor (offset 0, factor 1): earlier contracts are
back-adjusted, later ones forward-adjusted.

Candles follow the live bot's builder (trading-bot-v4 `bot/domain/candles.py`)
on close-only data: each minute is a bar with open = high = low = close, stamped
by its start (the table stamps a minute's end). Everything stays in memory.
"""

from __future__ import annotations

import math
from bisect import bisect_right
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta

import numpy as np
import pandas as pd

from backtest_bot import data
from backtest_bot.config import SESSION_MINUTES, Cell, RunConfig, timeframe_minutes
from backtest_bot.data import Candles
from backtest_bot.engine import MARKET_END, MARKET_START

BAR_MINUTES = 5


@dataclass(frozen=True)
class SeriesRoll:
    """One contract segment of the series. `offset`/`factor` apply to its raw prices."""

    session: date                 # first session on this contract
    expiry: date
    old_close: float | None       # previous contract's last close before the roll
    new_close: float | None       # this contract's close at that moment
    adjustment: str               # add | ratio
    offset: float                 # add: series = raw + offset
    factor: float                 # ratio: series = raw × factor
    late: bool = False            # a close came from before the previous session

    def apply(self, price):
        """Series price of a raw price. `add` rounds to 2 decimals (prices tick in
        0.05), which removes float noise and is exact."""
        if self.adjustment == "add":
            return np.round(price + self.offset, 2)
        return price * self.factor


@dataclass
class ContinuousSeries:
    candles: Candles              # signal timeframe, warm-up included
    bars: Candles                 # 5m bars from start_date
    rolls: list[SeriesRoll]
    notes: list[str] = field(default_factory=list)


def mapped_expiry(expiries: list[date], d: date, roll_days: int) -> date | None:
    """The nearest expiry whose roll date (expiry − roll_days) is after `d` (bot mapped_contract)."""
    i = bisect_right(expiries, d + timedelta(days=roll_days))
    return expiries[i] if i < len(expiries) else None


def chain(gaps: list[tuple[float, float]], anchor: int, adjustment: str) -> list[tuple[float, float]]:
    """(offset, factor) for every segment. `gaps[k]` is (old_close, new_close) at
    the roll from segment k to k+1; segment `anchor` keeps raw prices. Each roll
    makes `old_close` (adjusted by segment k) equal `new_close` (adjusted by k+1)."""
    n = len(gaps) + 1
    off = [0.0] * n
    fac = [1.0] * n
    for k in range(anchor, n - 1):                # forward
        old, new = gaps[k]
        if adjustment == "add":
            off[k + 1] = round(old + off[k] - new, 2)   # prices have 2 decimals
        else:
            fac[k + 1] = old * fac[k] / new
    for k in range(anchor - 1, -1, -1):           # backward
        old, new = gaps[k]
        if adjustment == "add":
            off[k] = round(new + off[k + 1] - old, 2)
        else:
            fac[k] = new * fac[k + 1] / old
    return list(zip(off, fac))


def bucket_starts(minute: np.ndarray, interval: int) -> np.ndarray:
    """Start minute of the candle holding a bar that starts at `minute`: the grid
    09:15 + k × interval, cut at 15:30 and midnight (engine.check_candle_bounds,
    bot CANDLE-2)."""
    start = MARKET_START + (minute - MARKET_START) // interval * interval
    start = np.where(minute >= MARKET_END, np.maximum(start, MARKET_END), start)
    return np.where(minute < MARKET_START, 0, start)


def build_candles(ts_end: np.ndarray, close: np.ndarray, interval: int) -> Candles:
    """Candles of `interval` minutes from minute-end stamped closes."""
    if len(ts_end) == 0:
        return Candles([], np.array([]), np.array([]), np.array([]), np.array([]))
    start = pd.DatetimeIndex(ts_end) - pd.Timedelta(minutes=1)
    day = start.normalize()
    minute = (start.hour * 60 + start.minute).to_numpy()
    key = day + pd.to_timedelta(bucket_starts(minute, interval), unit="m")
    df = pd.DataFrame({"ts": key, "c": close})
    g = df.groupby("ts", sort=True)["c"]
    out = pd.DataFrame({"open": g.first(), "high": g.max(), "low": g.min(),
                        "close": g.last()}).reset_index()
    return Candles.from_frame(out)


def _per_session(timeframe: str) -> int:
    return math.ceil(SESSION_MINUTES / timeframe_minutes(timeframe))


def load_continuous(con, symbol: str, timeframe: str, start: date, end: date, warmup: int,
                    roll_days: int, adjustment: str) -> ContinuousSeries:
    """The series start..end, with at least `warmup` signal candles before start
    when the data has them."""
    notes: list[str] = []
    expiries = data.future_expiry_list(con, symbol)
    need = math.ceil(warmup / _per_session(timeframe)) + 2 if warmup > 0 else 0
    lo = (data.future_session_floor(con, symbol, start, need) if need else None) or start
    sessions = data.future_sessions(con, symbol, lo, end)

    # Consecutive sessions on one mapped contract form a segment.
    segs: list[tuple[date, list[date]]] = []
    for d in sessions:
        e = mapped_expiry(expiries, d, roll_days)
        if e is None:
            notes.append(f"{symbol}: no futures expiry maps to {d} (roll_days "
                         f"{roll_days}); the series stops there")
            break
        if segs and segs[-1][0] == e:
            segs[-1][1].append(d)
        else:
            segs.append((e, [d]))
    if not segs:
        empty = build_candles(np.array([], dtype="datetime64[ns]"), np.array([]), 1)
        return ContinuousSeries(empty, empty, [], notes)

    gaps: list[tuple[float, float]] = []
    lates: list[bool] = []
    for k in range(len(segs) - 1):
        prev = segs[k][1][-1]                         # the session before the roll
        t = datetime.combine(prev, time.max)
        old = data.future_last_close(con, symbol, segs[k][0], t)
        new = data.future_last_close(con, symbol, segs[k + 1][0], t)
        if old is None or new is None or not (old.price > 0 and new.price > 0):
            notes.append(f"{symbol}: roll to {segs[k + 1][0]} on {segs[k + 1][1][0]} has "
                         "no closing price for one contract; no adjustment applied")
            gaps.append((1.0, 1.0))
            lates.append(True)
            continue
        late = old.ts.date() != prev or new.ts.date() != prev
        if late:
            notes.append(f"{symbol}: roll to {segs[k + 1][0]} on {segs[k + 1][1][0]} uses "
                         f"closes from {old.ts} / {new.ts} (none on {prev})")
        gaps.append((old.price, new.price))
        lates.append(late)

    anchor = next((k for k, (_, days) in enumerate(segs) if days[-1] >= start), len(segs) - 1)
    adj = chain(gaps, anchor, adjustment)
    rolls = [SeriesRoll(days[0], e, gaps[k - 1][0] if k else None,
                        gaps[k - 1][1] if k else None, adjustment, off, fac,
                        lates[k - 1] if k else False)
             for k, ((e, days), (off, fac)) in enumerate(zip(segs, adj))]

    ts_parts, px_parts, empty_days = [], [], []
    for (e, days), r in zip(segs, rolls):
        ts, px = data.future_minutes(con, symbol, e, days[0], days[-1])
        have = set(pd.DatetimeIndex(ts).date) if len(ts) else set()
        empty_days += [d for d in days if d not in have]
        ts_parts.append(ts)
        px_parts.append(r.apply(px))
    if empty_days:
        notes.append(f"{symbol}: {len(empty_days)} session(s) with no rows for the mapped "
                     f"contract, so no candles: {', '.join(map(str, empty_days[:10]))}"
                     + (" ..." if len(empty_days) > 10 else ""))
    ts_all = np.concatenate(ts_parts)
    px_all = np.concatenate(px_parts)
    candles = build_candles(ts_all, px_all, timeframe_minutes(timeframe))
    in_window = ts_all > np.datetime64(datetime.combine(start, time.min))
    bars = build_candles(ts_all[in_window], px_all[in_window], BAR_MINUTES)
    return ContinuousSeries(candles, bars, rolls, notes)


def series_key(cell: Cell) -> tuple | None:
    p = cell.params
    if not p.continuous:
        return None
    return (cell.instrument.symbol, p.timeframe, p.roll_days_before_expiry, p.adjustment)


def load_all(con, cfg: RunConfig, cells: list[Cell]) -> dict[tuple, ContinuousSeries]:
    """One series per (symbol, timeframe, roll_days, adjustment), with the largest
    warm-up any of its cells needs."""
    warm: dict[tuple, int] = {}
    for c in cells:
        k = series_key(c)
        if k is not None:
            warm[k] = max(warm.get(k, 0), c.params.warmup_candles)
    return {k: load_continuous(con, k[0], k[1], cfg.start_date, cfg.end_date, w, k[2], k[3])
            for k, w in warm.items()}
