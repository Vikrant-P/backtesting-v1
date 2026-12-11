"""The per-cell backtest loop (spec §3–§8, §7c).

One chronological pass over the 5m bars. Per bar, in order (spec §4
"Bar-by-bar mechanics", matching the live bot's event order):
  1. open the pending signal once its entry candle has started
  2. while a position is open:
     a. force-close on the last bar of the force-close day
     b. first bar of a date: the session open against the stop (`open_gap`)
     c. if the bar completes a stop-check candle: that candle's close against
        the stop as it was before any signal candle completing at the same time;
        a breach on the date's last check candle is discarded (counted)
     (b and c apply to `exit_rule: trailing_atr` only. The close-based rules
     instead arm an exit when a signal candle completes, and fill it at the
     open of the next 5m bar, before any other check: spec §4 "Exit rules".)
  3. ratchet the stop with every signal candle that has completed — after the
     check, so a tighter stop applies from the next check candle
  4. on exit, settle the trade (exit fill, P&L, costs, account) and pick the
     next signal straight away — unless a force-close rolls into the next
     contract (`roll_on_force_close`, spec §8), which keeps the stop state;
     otherwise mark the open position to market at the bar's close (reporting
     only — marks never feed a decision)
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import date, datetime, time, timedelta

from backtest_bot.account import Account, size_lots
from backtest_bot.config import Cell, RunConfig, timeframe_minutes
from backtest_bot.costs import trade_costs
from backtest_bot.data import Candles
from backtest_bot.indicators import compute_indicators
from backtest_bot.instruments import EntryFill, ExitFill, Marker, Vehicle
from backtest_bot.signals import LONG, Signal, SignalBook, initial_stop

BAR = timedelta(minutes=5)
MARKET_START = 9 * 60 + 15     # NSE regular session in minutes after midnight:
MARKET_END = 15 * 60 + 30      # 09:15–15:30. Candle grids start at MARKET_START.
DAY_MINUTES = 24 * 60

TRAILING_STOP = "trailing_stop"
OPEN_GAP = "open_gap"
FORCE_CLOSE = "force_close"
NO_DATA_ENTRY = "no_data_entry"
NO_DATA_EXIT = "no_data_exit"
INSUFFICIENT_MARGIN = "insufficient_margin"
# exit_rule -> the exit_reason of the close-based rules
RULE_REASONS = {"close_below_prev_open": "close_lt_prev_open",
                "open_below_prev_close": "open_lt_prev_close",
                "close_below_slow_sma": "close_lt_slow_ma",
                "close_below_fast_sma": "close_lt_fast_ma",
                "ratchet_close": "close_stop",
                "ratchet_low": "low_stop"}
BEYOND_STOP = "beyond_stop"        # a roll skipped: the price is beyond the carried stop

SIGNAL = "signal"                  # entry_kind: opened by a signal
ROLL = "roll"                      # entry_kind: opened by roll_on_force_close


@dataclass
class TradeRow:
    direction: str
    entry_ts: datetime
    entry_price: float
    exit_reason: str
    exit_ts: datetime | None = None
    initial_stop: float | None = None
    final_trailing_stop: float | None = None
    fill: EntryFill | None = None
    exit_prices: list[float | None] = field(default_factory=list)
    lots: int | None = None
    quantity: int | None = None
    margin_required: float | None = None
    equity_at_entry: float | None = None
    gross_pnl: float | None = None
    costs: object | None = None          # costs.Costs on filled trades
    net_pnl: float | None = None
    data_gap_count: int | None = None
    total_gap_minutes: int | None = None
    breaches_discarded: int | None = None  # closes beyond the stop on a date's last check candle
    worst_open_pnl: float | None = None   # lowest unrealised gross P&L at a bar close
    entry_kind: str = SIGNAL

    @property
    def filled(self) -> bool:
        return self.net_pnl is not None


@dataclass
class CellResult:
    cell: Cell
    rows: list[TradeRow]
    open_at_end: int
    gated_long: int
    gated_short: int
    # Equity at every 5m bar close while a filled trade was open (realised equity
    # + unrealised gross P&L), plus realised equity at each exit; seeded with
    # (None, starting_capital). Spec §12 "Mark-to-market drawdown".
    mtm_curve: list[tuple[datetime | None, float]] = field(default_factory=list)


@dataclass
class _Position:
    signal: Signal
    fill: EntryFill
    lots: int
    quantity: int
    margin_required: float
    equity_at_entry: float
    initial_stop: float | None      # None under the close-based exit rules
    stop: float | None
    force_close_day: date | None
    marker: Marker
    pending_exit: str | None = None  # close-based rules: exit at the next bar's open
    exit_stop: float | None = None   # close-based rules: the best level so far (highest for a LONG)
    marks: list[tuple[datetime, float]] = field(default_factory=list)
    worst: float | None = None
    hh: float | None = None
    ll: float | None = None
    gap_count: int = 0
    gap_minutes: int = 0
    discarded: int = 0
    rolled_at: datetime | None = None   # a rolled leg: its entry time ...
    rolled_ref: float | None = None     # ... and the underlying price then


def completion_times(candles: Candles, bars: Candles) -> list[datetime | None]:
    """When each signal candle completes: the next candle's ts on the same date,
    else the close of that date's last 5m bar (None if the date has no bars)."""
    last_close: dict[date, datetime] = {}
    for ts in bars.ts:
        last_close[ts.date()] = ts + BAR
    out: list[datetime | None] = []
    n = len(candles.ts)
    for i, ts in enumerate(candles.ts):
        if i + 1 < n and candles.ts[i + 1].date() == ts.date():
            out.append(candles.ts[i + 1])
        else:
            out.append(last_close.get(ts.date()))
    return out


@dataclass(frozen=True)
class CheckCompletion:
    end: datetime     # the check candle's end: the exit timestamp of a breach
    last: bool        # the date's last check candle: a breach is discarded


def check_candle_bounds(ts: datetime, interval: int) -> tuple[int, int]:
    """(start, end) in minutes after midnight of the check candle holding a bar at
    `ts`. Boundaries: MARKET_START + k × interval, MARKET_END and midnight, so a
    candle never spans midnight or market close (spec §4)."""
    minute = ts.hour * 60 + ts.minute
    if minute < MARKET_START:
        return 0, MARKET_START
    start = MARKET_START + (minute - MARKET_START) // interval * interval
    end = start + interval
    if minute < MARKET_END:
        end = min(end, MARKET_END)
    else:
        # past the close (special sessions): the grid continues, but a candle
        # straddling the close starts at MARKET_END
        start = max(start, MARKET_END)
    return start, min(end, DAY_MINUTES)


def check_completions(bars: Candles, interval: int) -> list[CheckCompletion | None]:
    """Per bar: the stop-check candle it completes, or None. A check candle
    completes on its last bar: the next bar is in a later check candle, on another
    date, or there is none. A candle with no bars does not exist."""
    out: list[CheckCompletion | None] = []
    n = len(bars.ts)
    for k, ts in enumerate(bars.ts):
        _, end = check_candle_bounds(ts, interval)
        nxt = bars.ts[k + 1] if k + 1 < n else None
        last_of_date = nxt is None or nxt.date() != ts.date()
        if not last_of_date and check_candle_bounds(nxt, interval)[1] == end:
            out.append(None)  # the next bar is in the same check candle
            continue
        end_ts = datetime.combine(ts.date(), time.min) + timedelta(minutes=end)
        out.append(CheckCompletion(end_ts, last_of_date or end == MARKET_END))
    return out


def force_close_day(expiry: date, days_before: int, trading_days: set[date],
                    entry_day: date) -> date:
    """expiry − days_before, stepped back over dates with no 5m data, never
    before the entry date (spec §8)."""
    target = expiry - timedelta(days=days_before)
    while target not in trading_days and target > entry_day:
        target -= timedelta(days=1)
    return max(target, entry_day)


def breached(direction: str, price: float, stop: float) -> bool:
    return price < stop if direction == LONG else price > stop


def run_cell(cfg: RunConfig, cell: Cell, candles: Candles, bars: Candles,
             vehicle: Vehicle) -> CellResult:
    p, inst = cell.params, cell.instrument
    mult = p.atr_multiplier
    rule = p.exit_rule
    atr_mode = rule == "trailing_atr"
    ind = compute_indicators(candles, p)
    book = SignalBook(candles, ind, p.warmup_candles,
                      datetime.combine(cfg.start_date, time.min), cfg.re_entry_mode,
                      p.enable_long_positions, p.enable_short_positions, p.entry_mode,
                      (p.momentum_points, p.momentum_method) if p.use_momentum_filter else None)
    account = Account(inst.starting_capital)
    realised = inst.starting_capital          # equity after the last filled trade
    mtm_curve: list[tuple[datetime | None, float]] = [(None, realised)]

    completions = sorted((t, i) for i, t in enumerate(completion_times(candles, bars))
                         if t is not None)
    checks = check_completions(bars, timeframe_minutes(p.stop_check_timeframe))
    trading_days = {ts.date() for ts in bars.ts}
    n_bars = len(bars.ts)
    rows: list[TradeRow] = []
    pos: _Position | None = None
    pending = book.next_signal()
    ci = 0

    def try_open(sig: Signal) -> _Position | None:
        fill = vehicle.resolve_entry(sig)
        if fill is None:
            rows.append(TradeRow(sig.direction, sig.entry_ts, sig.entry_ref_price,
                                 NO_DATA_ENTRY))
            return None
        equity = account.equity_at(sig.entry_ts)
        lots = size_lots(dynamic=cfg.dynamic_position_sizing, lot_size=inst.lot_size,
                         max_lots=inst.max_lots,
                         margin_utilization=cfg.margin_utilization,
                         equity=equity, margin_per_lot=fill.margin_per_lot)
        if lots < 1:
            rows.append(TradeRow(sig.direction, sig.entry_ts, sig.entry_ref_price,
                                 INSUFFICIENT_MARGIN, fill=fill, lots=0, quantity=0,
                                 equity_at_entry=equity))
            return None
        stop0 = initial_stop(sig, mult) if atr_mode else None
        fc_day = (force_close_day(fill.expiry, p.force_close_before_days_remain_expiry,
                                  trading_days, sig.entry_ts.date())
                  if fill.expiry is not None else None)
        quantity = lots * fill.units_per_lot
        until = (datetime.combine(fc_day + timedelta(days=1), time.min)
                 if fc_day is not None else None)
        marker = vehicle.marker(fill, sig.direction, quantity, sig.entry_ts, until)
        return _Position(sig, fill, lots, quantity, lots * fill.margin_per_lot,
                         equity, stop0, stop0, fc_day, marker)

    def settle(pos: _Position, exit_ts: datetime, exit_underlying: float,
               reason: str) -> None:
        nonlocal realised
        sig, fill = pos.signal, pos.fill
        rolled = pos.rolled_at is not None
        row = TradeRow(sig.direction, pos.rolled_at if rolled else sig.entry_ts,
                       pos.rolled_ref if rolled else sig.entry_ref_price, reason,
                       exit_ts=exit_ts, initial_stop=pos.initial_stop,
                       final_trailing_stop=pos.stop if atr_mode else pos.exit_stop,
                       fill=fill, lots=pos.lots,
                       quantity=pos.quantity, margin_required=pos.margin_required,
                       equity_at_entry=pos.equity_at_entry,
                       data_gap_count=pos.gap_count, total_gap_minutes=pos.gap_minutes,
                       breaches_discarded=pos.discarded,
                       entry_kind=ROLL if rolled else SIGNAL)
        out = vehicle.resolve_exit(fill, sig.direction, exit_ts, exit_underlying)
        if not isinstance(out, ExitFill):
            row.exit_reason = NO_DATA_EXIT
            row.exit_prices = out.partial_prices
        else:
            row.exit_prices = out.prices
            row.gross_pnl = vehicle.gross_pnl(sig.direction, fill, out.prices, pos.quantity)
            row.costs = trade_costs(vehicle.cost_orders(fill, out.prices, pos.quantity),
                                    cfg.cost_model_enabled)
            row.net_pnl = row.gross_pnl - row.costs.total
            row.worst_open_pnl = pos.worst
            account.record(out.fill_ts, row.net_pnl)
            # Marks of a trade with no exit price are dropped, like its P&L.
            realised = realised + row.net_pnl
            mtm_curve.extend(pos.marks)
            mtm_curve.append((exit_ts, realised))
        rows.append(row)
        return row

    def try_roll(old: _Position, ts: datetime, price: float) -> _Position | None:
        """Re-enter the force-closed direction in the next contract (spec §8),
        carrying the stop state over. None (stay flat) when the roll is skipped."""
        sig = old.signal
        d = sig.direction
        if not (p.enable_long_positions if d == LONG else p.enable_short_positions):
            return None
        if atr_mode and breached(d, price, old.stop):
            rows.append(TradeRow(d, ts, price, BEYOND_STOP, initial_stop=old.stop,
                                 entry_kind=ROLL))
            return None
        fill = vehicle.resolve_entry(replace(sig, entry_ts=ts, entry_ref_price=price))
        if fill is None:
            rows.append(TradeRow(d, ts, price, NO_DATA_ENTRY, initial_stop=old.stop,
                                 entry_kind=ROLL))
            return None
        lots = size_lots(dynamic=cfg.dynamic_position_sizing, lot_size=inst.lot_size,
                         max_lots=inst.max_lots,
                         margin_utilization=cfg.margin_utilization,
                         equity=realised, margin_per_lot=fill.margin_per_lot)
        if lots < 1:
            rows.append(TradeRow(d, ts, price, INSUFFICIENT_MARGIN, initial_stop=old.stop,
                                 fill=fill, lots=0, quantity=0, equity_at_entry=realised,
                                 entry_kind=ROLL))
            return None
        fc_day = force_close_day(fill.expiry, p.force_close_before_days_remain_expiry,
                                 trading_days, ts.date())
        quantity = lots * fill.units_per_lot
        until = datetime.combine(fc_day + timedelta(days=1), time.min)
        marker = vehicle.marker(fill, d, quantity, ts, until)
        return _Position(sig, fill, lots, quantity, lots * fill.margin_per_lot, realised,
                         old.stop, old.stop, fc_day, marker, exit_stop=old.exit_stop,
                         hh=old.hh, ll=old.ll, rolled_at=ts, rolled_ref=price)

    def ratchet(due: list[int]) -> None:
        """Apply completed signal candles to the open position's stop (spec §4)."""
        for i in due:
            if pos is None or candles.ts[i] < pos.signal.entry_ts:
                continue
            atr_i = float(ind.atr[i])
            if atr_i != atr_i:  # NaN: carry everything unchanged
                continue
            if pos.signal.direction == LONG:
                pos.hh = candles.high[i] if pos.hh is None else max(pos.hh, candles.high[i])
                pos.stop = max(pos.stop, float(pos.hh) - atr_i * mult)
            else:
                pos.ll = candles.low[i] if pos.ll is None else min(pos.ll, candles.low[i])
                pos.stop = min(pos.stop, float(pos.ll) + atr_i * mult)

    def evaluate(due: list[int]) -> None:
        """Apply completed signal candles to the open position's exit rule: ratchet
        the ATR stop, or test a close-based rule and arm `pending_exit` (spec §4
        "Exit rules"). Candles before the entry candle are skipped; the entry
        candle itself is the first one tested."""
        if atr_mode:
            ratchet(due)
            return
        for i in due:
            if pos is None or pos.pending_exit is not None:
                return
            if candles.ts[i] < pos.signal.entry_ts or i == 0:
                continue
            long = pos.signal.direction == LONG
            close_i = float(candles.close[i])
            test = close_i
            if rule == "close_below_prev_open":
                level = float(candles.open[i - 1])
            elif rule == "open_below_prev_close":
                level, test = float(candles.close[i - 1]), float(candles.open[i])
            elif rule == "close_below_slow_sma":
                level = float(ind.slow_ma[i])
            elif rule == "close_below_fast_sma":
                level = float(ind.sma[i])
            elif rule == "ratchet_close":
                level = close_i
            else:  # ratchet_low
                level = float(candles.low[i] if long else candles.high[i])
            # The stop only moves in the trade's favour; a NaN level changes nothing.
            if level == level:
                if pos.exit_stop is None:
                    pos.exit_stop = level
                else:
                    pos.exit_stop = (max(pos.exit_stop, level) if long
                                     else min(pos.exit_stop, level))
            hit = pos.exit_stop is not None and (
                test < pos.exit_stop if long else test > pos.exit_stop)
            if hit:
                pos.pending_exit = RULE_REASONS[rule]

    for k in range(n_bars):
        ts = bars.ts[k]
        bar_open, bar_close = float(bars.open[k]), float(bars.close[k])
        prev_ts = bars.ts[k - 1] if k > 0 else None
        next_ts = bars.ts[k + 1] if k + 1 < n_bars else None
        close_time = ts + BAR
        chk = checks[k]

        # Signal candles completed by this bar's close, in time order with the checks
        # (the bot's order on equal times: session open, check, ratchet). Those that
        # completed before the bar started (after a data hole) ratchet before every
        # check; those completing before the check candle's end, before its breach
        # test; the rest after it.
        check_time = chk.end if chk is not None else close_time
        early: list[int] = []
        before: list[int] = []
        after: list[int] = []
        while ci < len(completions) and completions[ci][0] <= close_time:
            t, i = completions[ci]
            ci += 1
            # The close-based rules fill at the next bar's open, so a candle completing
            # exactly at this bar's start (a data hole) is already due for it.
            late = t < ts or (t == ts and not atr_mode)
            (early if late else before if t < check_time else after).append(i)

        # 1. open the pending signal at its entry candle
        while pos is None and pending is not None and ts >= pending.entry_ts:
            pos = try_open(pending)
            if pos is None:
                book.on_skip()
                pending = book.next_signal()
            else:
                pending = None

        if pos is None:
            continue

        # 2. checks, in the live bot's order
        evaluate(early)
        direction = pos.signal.direction
        exit_ts = exit_px = reason = None
        if (pos.force_close_day is not None
                and (next_ts is None or next_ts.date() != ts.date())
                and ts.date() >= pos.force_close_day):
            exit_ts, exit_px, reason = close_time, bar_close, FORCE_CLOSE
        else:
            if prev_ts is None or prev_ts.date() != ts.date():
                if atr_mode and breached(direction, bar_open, pos.stop):  # session open
                    exit_ts, exit_px, reason = ts, bar_open, OPEN_GAP
            elif (ts - prev_ts).total_seconds() / 60.0 > cfg.max_data_gap_minutes:
                pos.gap_count += 1                               # reported only
                pos.gap_minutes += int((ts - prev_ts).total_seconds() / 60.0 - 5)
            if exit_ts is None and pos.pending_exit is not None:
                exit_ts, exit_px, reason = ts, bar_open, pos.pending_exit
            if exit_ts is None:
                evaluate(before)
                if atr_mode and chk is not None and breached(direction, bar_close, pos.stop):
                    if chk.last:
                        pos.discarded += 1  # market closed: the next open decides
                    else:
                        exit_ts, exit_px, reason = chk.end, bar_close, TRAILING_STOP

        # 3. on exit: settle and look for the next signal straight away
        if exit_ts is not None:
            row = settle(pos, exit_ts, exit_px, reason)
            new = None
            if (p.roll_on_force_close and row.exit_reason == FORCE_CLOSE
                    and next_ts is not None):
                # Rolls only after a filled force-close, and never on the last bar.
                new = try_roll(pos, close_time, bar_close)
            if new is None:
                book.on_exit(direction, exit_ts)
                pos = None
                pending = book.next_signal()
                continue
            pos = new  # the rolled leg: ratchet and mark it like any open position

        # 4. still open: ratchet after the breach test
        evaluate(after)

        # 5. mark to market at the bar's close
        u = pos.marker(close_time, bar_close)
        pos.marks.append((close_time, realised + u))
        if pos.worst is None or u < pos.worst:
            pos.worst = u

    return CellResult(cell, rows, 1 if pos is not None else 0,
                      book.gated["LONG"], book.gated["SHORT"], mtm_curve)
