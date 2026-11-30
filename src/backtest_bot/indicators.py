"""Indicators via ta-lib (spec §3, §4): SMA, optional filter SMA, Wilder ATR,
and the long/short trigger lines."""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np
import talib

from backtest_bot.config import Params
from backtest_bot.data import Candles


@dataclass(frozen=True)
class Indicators:
    sma: np.ndarray
    filter_sma: np.ndarray | None
    atr: np.ndarray
    long_line: np.ndarray   # LONG fires on a close crossing above this
    short_line: np.ndarray  # SHORT fires on a close crossing below this


def compute_indicators(candles: Candles, params: Params) -> Indicators:
    sma = talib.SMA(candles.close, timeperiod=params.sma_period)
    atr = talib.ATR(candles.high, candles.low, candles.close,
                    timeperiod=params.atr_period)
    if params.enable_long_sma_filter:
        fsma = talib.SMA(candles.close, timeperiod=params.long_sma_filter_period)
        # np.maximum/np.minimum propagate NaN: no line until both SMAs exist.
        return Indicators(sma, fsma, atr, np.maximum(sma, fsma), np.minimum(sma, fsma))
    return Indicators(sma, None, atr, sma, sma)
