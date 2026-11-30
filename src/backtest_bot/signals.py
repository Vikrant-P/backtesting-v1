"""Cross detection and signal selection (spec §3).

`detect_crosses` is pure. `SignalBook` owns the eligibility and re-entry
state for one cell and answers "which signal opens the next position?".
"""

from __future__ import annotations

import bisect
from dataclasses import dataclass
from datetime import datetime

import numpy as np

from backtest_bot.data import Candles
from backtest_bot.indicators import Indicators

LONG, SHORT = "LONG", "SHORT"


def sides(close: np.ndarray, line: np.ndarray) -> np.ndarray:
    """+1 above, −1 below; an exact tie or a NaN line keeps the previous side (0 at start)."""
    out = np.zeros(len(close), dtype=int)
    prev = 0
    for i in range(len(close)):
        line_i = line[i]
        if line_i == line_i:  # not NaN
            if close[i] > line_i:
                prev = 1
            elif close[i] < line_i:
                prev = -1
        out[i] = prev
    return out


@dataclass(frozen=True)
class Cross:
    direction: str
    index: int  # the crossover candle; entry is index + 1


def detect_crosses(close: np.ndarray, long_line: np.ndarray,
                   short_line: np.ndarray) -> list[Cross]:
    """LONG: close crosses above long_line. SHORT: close crosses below short_line.

    A cross needs non-NaN line values on both candles and the previous candle
    on the opposite side. A cross on the final candle is dropped (no entry candle).
    """
    n = len(close)
    long_side = sides(close, long_line)
    short_side = (long_side if short_line is long_line
                  else sides(close, short_line))
    long_valid = ~np.isnan(long_line)
    short_valid = ~np.isnan(short_line)
    out: list[Cross] = []
    for i in range(1, n - 1):  # n - 1: no cross on the last candle
        if long_valid[i] and long_valid[i - 1] and long_side[i] == 1 and long_side[i - 1] == -1:
            out.append(Cross(LONG, i))
        elif (short_valid[i] and short_valid[i - 1]
              and short_side[i] == -1 and short_side[i - 1] == 1):
            out.append(Cross(SHORT, i))
    return out


@dataclass(frozen=True)
class Signal:
    direction: str
    crossover_index: int
    crossover_ts: datetime
    entry_ts: datetime
    entry_ref_price: float     # underlying entry-candle open (spec §3)
    atr_at_crossover: float    # read at the crossover candle, never the entry candle


class SignalBook:
    """Per-cell signal selection: eligibility, direction gating and re-entry arming."""

    def __init__(self, candles: Candles, ind: Indicators, warmup: int,
                 start_ts: datetime, re_entry_mode: str,
                 enable_long: bool = True, enable_short: bool = True):
        self.c = candles
        self.ind = ind
        self.warmup = warmup
        self.start_ts = start_ts
        self.mode = re_entry_mode
        self.enable = {LONG: enable_long, SHORT: enable_short}
        self.crosses = detect_crosses(candles.close, ind.long_line, ind.short_line)
        self._entry_ts = [candles.ts[x.index + 1] for x in self.crosses]
        self.armed = True
        self.watermark: datetime | None = None  # candidates need entry_ts > watermark
        self.arm_index: int | None = None       # first arming candle after an exit
        self.gated = {LONG: 0, SHORT: 0}

    def next_signal(self) -> Signal | None:
        """The first eligible cross after the watermark, or None."""
        start = (0 if self.watermark is None
                 else bisect.bisect_right(self._entry_ts, self.watermark))
        for k in range(start, len(self.crosses)):
            cross = self.crosses[k]
            i = cross.index
            if i < self.warmup or self.c.ts[i] < self.start_ts:
                continue
            if not self.armed:
                if self.arm_index is None or self.arm_index >= i:
                    continue
                self.armed = True
            entry_ts = self._entry_ts[k]
            if not self.enable[cross.direction]:
                self.gated[cross.direction] += 1
                self.watermark = entry_ts
                continue
            self.watermark = entry_ts
            return Signal(
                direction=cross.direction,
                crossover_index=i,
                crossover_ts=self.c.ts[i],
                entry_ts=entry_ts,
                entry_ref_price=float(self.c.open[i + 1]),
                atr_at_crossover=float(self.ind.atr[i]),
            )
        return None

    def on_skip(self) -> None:
        """The signal never filled: armed again in both modes (spec §3)."""
        self.armed = True

    def on_exit(self, direction: str, exit_ts: datetime) -> None:
        if self.watermark is None or exit_ts > self.watermark:
            self.watermark = exit_ts
        if self.mode == "immediate":
            self.armed = True
            return
        self.armed = False
        self.arm_index = self._find_arming_candle(direction, exit_ts)

    def _find_arming_candle(self, direction: str, exit_ts: datetime) -> int | None:
        """First candle starting strictly after the exit that closes strictly beyond
        the trigger line on the side opposite the closed trade."""
        close = self.c.close
        line = self.ind.long_line if direction == LONG else self.ind.short_line
        for j in range(bisect.bisect_right(self.c.ts, exit_ts), len(close)):
            v = line[j]
            if v != v:
                continue
            if (direction == LONG and close[j] < v) or (direction == SHORT and close[j] > v):
                return j
        return None
