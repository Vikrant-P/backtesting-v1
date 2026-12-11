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


@dataclass(frozen=True)
class Cross:
    direction: str
    index: int  # the crossover candle; entry is index + 1


def _rising(x: np.ndarray, n: int) -> np.ndarray:
    """out[i]: x[i-n+2..i] each above the value before it (n points, n-1 steps);
    False until n points exist."""
    up = np.zeros(len(x), dtype=bool)
    up[1:] = x[1:] > x[:-1]
    out = np.zeros(len(x), dtype=bool)
    for i in range(n - 1, len(x)):
        out[i] = up[i - n + 2:i + 1].all()
    return out


def momentum_masks(candles: Candles, points: int,
                   method: str) -> tuple[np.ndarray, np.ndarray]:
    """The optional momentum filter (spec §3): per candle `i`, is the move over the
    last `points` candles (the signal candle `i` is the last point) rising / falling?

      strict_closes  every close beyond the one before it
      net_closes     close[i] beyond close[i - points + 1]
      highs_lows     every high AND every low beyond the one before it

    Returns (rising, falling); NaN compares False, and candles with fewer than
    `points` points before them are False.
    """
    c, h, l = candles.close, candles.high, candles.low
    n = len(c)
    if method == "net_closes":
        rising, falling = np.zeros(n, dtype=bool), np.zeros(n, dtype=bool)
        if n >= points:
            rising[points - 1:] = c[points - 1:] > c[:n - points + 1]
            falling[points - 1:] = c[points - 1:] < c[:n - points + 1]
        return rising, falling
    if method == "strict_closes":
        return _rising(c, points), _rising(-c, points)
    return (_rising(h, points) & _rising(l, points),
            _rising(-h, points) & _rising(-l, points))


def detect_crosses(close: np.ndarray, long_line: np.ndarray,
                   short_line: np.ndarray,
                   rising: np.ndarray | None = None,
                   falling: np.ndarray | None = None) -> list[Cross]:
    """The live bot's `sma_cross` rule (spec §3):

      LONG on t:  close[t-1] <= long_line[t-1]  and close[t] > long_line[t]
      SHORT on t: close[t-1] >= short_line[t-1] and close[t] < short_line[t]

    A close exactly on the line counts as "not above" / "not below". Both line
    values must be non-NaN (NaN comparisons are False, so this holds by itself).
    A cross on the final candle is dropped (no entry candle). With the momentum
    filter on (`rising`/`falling` masks), a cross that fails it is simply not a
    candidate: it never touches the re-entry arming, which is candle-based.
    """
    n = len(close)
    out: list[Cross] = []
    for i in range(1, n - 1):  # n - 1: no cross on the last candle
        if close[i - 1] <= long_line[i - 1] and close[i] > long_line[i]:
            if rising is None or rising[i]:
                out.append(Cross(LONG, i))
        elif close[i - 1] >= short_line[i - 1] and close[i] < short_line[i]:
            if falling is None or falling[i]:
                out.append(Cross(SHORT, i))
    return out


def detect_states(close: np.ndarray, long_line: np.ndarray,
                  short_line: np.ndarray,
                  rising: np.ndarray | None = None,
                  falling: np.ndarray | None = None) -> list[Cross]:
    """`entry_mode: state` (the Pine strategy's entry): every candle that closes
    beyond its trigger line is a candidate, whether or not it just crossed.

      LONG on t:  close[t] > long_line[t]
      SHORT on t: close[t] < short_line[t]

    The SignalBook only ever takes one while flat, so this is "enter whenever
    flat and price is above (below) the line". A candle on the final index is
    dropped (no entry candle). NaN lines never match. `rising`/`falling` are the
    optional momentum masks (see `detect_crosses`).
    """
    n = len(close)
    out: list[Cross] = []
    for i in range(n - 1):
        if close[i] > long_line[i]:
            if rising is None or rising[i]:
                out.append(Cross(LONG, i))
        elif close[i] < short_line[i]:
            if falling is None or falling[i]:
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


def initial_stop(sig: Signal, atr_multiplier: float) -> float:
    """The trailing stop's starting level (spec §4): entry reference ∓ ATR × multiplier."""
    atr_dist = sig.atr_at_crossover * atr_multiplier
    return (sig.entry_ref_price - atr_dist if sig.direction == LONG
            else sig.entry_ref_price + atr_dist)


class SignalBook:
    """Per-cell signal selection: eligibility, direction gating and re-entry arming."""

    def __init__(self, candles: Candles, ind: Indicators, warmup: int,
                 start_ts: datetime, re_entry_mode: str,
                 enable_long: bool = True, enable_short: bool = True,
                 entry_mode: str = "cross",
                 momentum: tuple[int, str] | None = None):
        self.c = candles
        self.ind = ind
        self.warmup = warmup
        self.start_ts = start_ts
        self.mode = re_entry_mode
        self.enable = {LONG: enable_long, SHORT: enable_short}
        self.state_entry = entry_mode == "state"
        detect = detect_states if self.state_entry else detect_crosses
        masks = (momentum_masks(candles, *momentum) if momentum is not None
                 else (None, None))
        self.crosses = detect(candles.close, ind.long_line, ind.short_line, *masks)
        self._entry_ts = [candles.ts[x.index + 1] for x in self.crosses]
        self.armed = True
        self.watermark: datetime | None = None  # candidates need entry_ts > watermark
        # After an exit, entry_ts == watermark is allowed too when the crossover
        # candle completes exactly at the exit (spec §3 "Re-entry").
        self.at_exit = False
        self.arm_index: int | None = None       # first arming candle after an exit
        self.gated = {LONG: 0, SHORT: 0}

    def next_signal(self) -> Signal | None:
        """The first eligible cross after the watermark, or None."""
        if self.watermark is None:
            start = 0
        elif self.at_exit:
            start = bisect.bisect_left(self._entry_ts, self.watermark)
        else:
            start = bisect.bisect_right(self._entry_ts, self.watermark)
        for k in range(start, len(self.crosses)):
            cross = self.crosses[k]
            i = cross.index
            if i < self.warmup or self.c.ts[i] < self.start_ts:
                continue
            if self._entry_ts[k] == self.watermark and not self._completes_at_entry(i):
                continue  # completed before the exit, while the position was still open
            if not self.armed:
                if self.arm_index is None or self.arm_index >= i:
                    continue
                self.armed = True
            entry_ts = self._entry_ts[k]
            self.watermark, self.at_exit = entry_ts, False
            if not self.enable[cross.direction]:
                if not self.state_entry:  # in state mode every candle would count
                    self.gated[cross.direction] += 1
                continue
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

    def _completes_at_entry(self, i: int) -> bool:
        """The crossover candle completes at its entry candle's start: the next
        candle is on the same date (spec §4 "Signal candle completion")."""
        return self.c.ts[i].date() == self.c.ts[i + 1].date()

    def on_exit(self, direction: str, exit_ts: datetime) -> None:
        """Candidates after an exit need entry_ts >= exit_ts. Equality is allowed
        only for a cross that completes at exit_ts: the live bot tests the stop
        before it evaluates a signal candle ending at the same moment."""
        if self.state_entry:
            # The strategy is flat from the exit: the first candle that can signal
            # is one that completes after it, so entry_ts must be strictly later.
            if self.watermark is None or exit_ts > self.watermark:
                self.watermark, self.at_exit = exit_ts, False
            self.armed = True
            return
        if self.watermark is None or exit_ts > self.watermark:
            self.watermark, self.at_exit = exit_ts, True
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
