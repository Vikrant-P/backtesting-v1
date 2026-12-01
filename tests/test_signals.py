"""Trigger lines, cross detection and re-entry (spec §3)."""

from __future__ import annotations

from datetime import datetime, timedelta

import numpy as np

from backtest_bot.data import Candles
from backtest_bot.indicators import Indicators
from backtest_bot.signals import LONG, SHORT, Cross, SignalBook, detect_crosses

NaN = float("nan")


def arr(*xs):
    return np.array(xs, dtype=float)


def test_close_on_the_line_counts_as_not_above():
    # above, exactly on the line, above → LONG on the third candle (the bot's sma_cross)
    close, sma = arr(3, 2, 3, 3), arr(2, 2, 2, 2)
    assert detect_crosses(close, sma, sma) == [Cross(LONG, 2)]


def test_close_on_the_line_counts_as_not_below():
    close, sma = arr(1, 2, 1, 1), arr(2, 2, 2, 2)
    assert detect_crosses(close, sma, sma) == [Cross(SHORT, 2)]


def test_landing_on_the_line_is_not_a_cross():
    # below → on the line → below: no LONG (not above) and no SHORT (the tie isn't below)
    close, sma = arr(1, 2, 2, 1, 1), arr(2, 2, 2, 2, 2)
    assert detect_crosses(close, sma, sma) == [Cross(SHORT, 3)]


def test_cross_through_the_line_still_fires():
    close, sma = arr(1, 2, 3, 2), arr(2, 2, 2, 2)
    # 1 below, 2 on the line, 3 above → LONG on index 2; the last candle can't signal.
    assert detect_crosses(close, sma, sma) == [Cross(LONG, 2)]


def test_cross_needs_valid_line_on_both_candles():
    close, sma = arr(1, 3, 1, 3, 3), arr(NaN, 2, 2, 2, 2)
    out = detect_crosses(close, sma, sma)
    assert [(c.direction, c.index) for c in out] == [(SHORT, 2), (LONG, 3)]


def test_cross_on_last_candle_dropped():
    assert detect_crosses(arr(1, 3), arr(2, 2), arr(2, 2)) == []


def test_filter_on_long_fires_when_second_sma_is_crossed():
    # spec §3 worked example: candle 1 above SMA(7) but below SMA(50); candle 2 above both.
    close = arr(24600, 24750, 24760)
    sma7 = arr(24550, 24580, 24590)
    sma50 = arr(24700, 24705, 24710)
    long_line, short_line = np.maximum(sma7, sma50), np.minimum(sma7, sma50)
    out = detect_crosses(close, long_line, short_line)
    assert [(c.direction, c.index) for c in out] == [(LONG, 1)]


def test_filter_on_short_uses_lower_line():
    close = arr(105, 98, 94, 94)
    sma = arr(100, 100, 100, 100)
    fsma = arr(95, 95, 95, 95)
    out = detect_crosses(close, np.maximum(sma, fsma), np.minimum(sma, fsma))
    # 98 is below SMA but above the filter SMA: no SHORT until 94 < both.
    assert [(c.direction, c.index) for c in out] == [(SHORT, 2)]


# --- SignalBook -----------------------------------------------------------------

T0 = datetime(2020, 1, 6, 9, 15)


def book_for(closes, opens=None, mode="strict_reset", warmup=0, start=None,
             long_ok=True, short_ok=True, line=None):
    n = len(closes)
    ts = [T0 + timedelta(hours=4 * i) for i in range(n)]
    close = arr(*closes)
    candles = Candles(ts, arr(*(opens or closes)), close + 5, close - 5, close)
    line = arr(*(line or [100.0] * n))
    ind = Indicators(line, None, arr(*[10.0] * n), line, line)
    return SignalBook(candles, ind, warmup, start or T0, mode, long_ok, short_ok), ts


def test_signal_fields_use_crossover_and_entry_candles():
    book, ts = book_for([99, 101, 102], opens=[99, 101, 103])
    sig = book.next_signal()
    assert sig.direction == LONG and sig.crossover_index == 1
    assert sig.entry_ts == ts[2] and sig.entry_ref_price == 103.0
    assert sig.atr_at_crossover == 10.0


def test_warmup_and_start_gate():
    book, ts = book_for([99, 101, 99, 101, 99], warmup=2)
    assert book.next_signal().crossover_index == 2
    book, ts = book_for([99, 101, 99, 101, 99], start=T0 + timedelta(hours=12))
    assert book.next_signal().crossover_index == 3


def test_strict_reset_needs_close_back_across_then_new_cross():
    # LONG at 1; exit at ts[2]; candle 3 closes below (arms) and crosses SHORT itself,
    # which is ignored; next cross (LONG at 4) fires.
    book, ts = book_for([99, 101, 102, 99, 101, 101])
    assert book.next_signal().crossover_index == 1
    book.on_exit(LONG, ts[2])
    sig = book.next_signal()
    assert (sig.direction, sig.crossover_index) == (LONG, 4)


def test_immediate_takes_the_next_cross_in_either_direction():
    book, ts = book_for([99, 101, 102, 99, 101, 101], mode="immediate")
    book.next_signal()
    book.on_exit(LONG, ts[2])
    sig = book.next_signal()
    assert (sig.direction, sig.crossover_index) == (SHORT, 3)


def test_arming_candle_must_start_after_exit():
    # Exit exactly at ts[3]: candle 3 (closing below) starts AT the exit, so it can't arm.
    book, ts = book_for([99, 101, 102, 99, 101, 99, 101, 101])
    book.next_signal()
    book.on_exit(LONG, ts[3])
    sig = book.next_signal()
    # candle 5 (99) arms; cross at 6 fires
    assert (sig.direction, sig.crossover_index) == (LONG, 6)


def test_cross_whose_entry_is_before_exit_is_ignored():
    book, ts = book_for([99, 101, 99, 101, 101], mode="immediate")
    book.next_signal()                          # LONG at 1, entry ts[2]
    book.on_exit(LONG, ts[3] + timedelta(minutes=5))  # SHORT at 2 enters at ts[3] < exit
    sig = book.next_signal()
    assert sig.crossover_index == 3


def test_cross_completing_at_the_exit_enters_at_the_exit():
    # Exit at ts[3]; the SHORT on candle 2 completes at ts[3] (same date) and its
    # entry candle starts at the exit: the bot tests the stop first, then the signal.
    book, ts = book_for([99, 101, 99, 101, 101], mode="immediate")
    book.next_signal()
    book.on_exit(LONG, ts[3])
    sig = book.next_signal()
    assert (sig.direction, sig.crossover_index, sig.entry_ts) == (SHORT, 2, ts[3])


def test_cross_from_an_earlier_date_does_not_enter_at_an_open_gap_exit():
    # Candles 09:15 / 13:15 daily. A SHORT on day 1's 13:15 candle completes at day 1's
    # close, while the position is still open; an open_gap exit at day 2's 09:15 must
    # not take it, although its entry candle starts at the exit.
    day = [T0, T0 + timedelta(hours=4)]
    ts = day + [t + timedelta(days=1) for t in day] + [t + timedelta(days=2) for t in day]
    close = arr(99, 101, 99, 101, 101, 101)
    line = arr(*[100.0] * 6)
    candles = Candles(ts, close, close + 5, close - 5, close)
    book = SignalBook(candles, Indicators(line, None, line / 10, line, line), 0, T0,
                      "immediate")
    assert book.next_signal().crossover_index == 1       # LONG, entry ts[2]
    book.on_exit(LONG, ts[2])                            # day 2 open; SHORT at 2 enters ts[3]
    sig = book.next_signal()
    assert (sig.direction, sig.crossover_index) == (SHORT, 2)
    book.on_exit(SHORT, ts[4])                           # day 3 open
    assert book.next_signal() is None                    # LONG at 3 completed on day 2


def test_skip_rearms_and_moves_on():
    book, ts = book_for([99, 101, 99, 101, 101])
    assert book.next_signal().crossover_index == 1
    book.on_skip()
    assert book.next_signal().crossover_index == 2


def test_direction_gate_counts_and_never_fires_later():
    book, ts = book_for([99, 101, 99, 101, 99, 99], long_ok=False)
    sig = book.next_signal()
    assert (sig.direction, sig.crossover_index) == (SHORT, 2)
    assert book.gated == {LONG: 1, SHORT: 0}
    book.on_exit(SHORT, ts[3])
    book.next_signal()
    assert book.gated[LONG] == 1  # LONG at 3 has entry ts[4] > exit but book is unarmed
