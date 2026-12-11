"""Indicators via ta-lib (spec §3, §4): the trigger MA (SMA or EMA), optional
slow/filter MA, Wilder ATR, and the long/short trigger lines."""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np
import talib

from backtest_bot.config import Params
from backtest_bot.data import Candles


@dataclass(frozen=True)
class Indicators:
    sma: np.ndarray                 # the trigger MA (SMA or EMA, per ma_type)
    filter_sma: np.ndarray | None   # the slow MA, when the filter is on
    atr: np.ndarray
    long_line: np.ndarray   # LONG fires on a close crossing above this
    short_line: np.ndarray  # SHORT fires on a close crossing below this
    slow_ma: np.ndarray | None = None  # the slow MA when the filter or the slow-MA exit needs it


def moving_average(close: np.ndarray, period: int, ma_type: str) -> np.ndarray:
    return talib.EMA(close, timeperiod=period) if ma_type == "ema" \
        else talib.SMA(close, timeperiod=period)


def compute_indicators(candles: Candles, params: Params) -> Indicators:
    sma = moving_average(candles.close, params.sma_period, params.ma_type)
    atr = talib.ATR(candles.high, candles.low, candles.close,
                    timeperiod=params.atr_period)
    needs_slow = (params.enable_long_sma_filter
                  or params.exit_rule == "close_below_slow_sma")
    slow = (moving_average(candles.close, params.long_sma_filter_period, params.ma_type)
            if needs_slow else None)
    if params.enable_long_sma_filter:
        # np.maximum/np.minimum propagate NaN: no line until both MAs exist.
        return Indicators(sma, slow, atr, np.maximum(sma, slow), np.minimum(sma, slow), slow)
    return Indicators(sma, None, atr, sma, sma, slow)
