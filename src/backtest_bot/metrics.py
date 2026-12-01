"""Per-cell summary metrics (spec §12)."""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import datetime

from backtest_bot.engine import (
    INSUFFICIENT_MARGIN,
    NO_DATA_ENTRY,
    NO_DATA_EXIT,
    CellResult,
    TradeRow,
)

Curve = list[tuple[datetime | None, float]]


def equity_curve(starting_capital: float, filled: list[TradeRow]) -> Curve:
    """Seed (None, starting_capital), then equity after each filled trade at its exit_ts."""
    curve: Curve = [(None, starting_capital)]
    eq = starting_capital
    for r in filled:
        eq = eq + r.net_pnl
        curve.append((r.exit_ts, eq))
    return curve


def max_drawdown(curve: Curve) -> float:
    """Largest peak-to-trough fall in currency on the closed-trade curve."""
    peak, worst = curve[0][1], 0.0
    for _, e in curve[1:]:
        if e > peak:
            peak = e
        if peak - e > worst:
            worst = peak - e
    return worst


def max_drawdown_pct(curve: Curve) -> float:
    """Largest fall from a running peak as a percentage of that peak."""
    peak, worst = curve[0][1], 0.0
    for _, e in curve[1:]:
        if e > peak:
            peak = e
        if peak > 0 and (peak - e) / peak * 100.0 > worst:
            worst = (peak - e) / peak * 100.0
    return worst


def drawdown_episodes(curve: Curve) -> list[tuple[float, float, datetime, datetime]]:
    """(peak, trough, start, end) per episode (spec §12 "Drawdown episode semantics").

    Opens on e < peak, closes on e >= peak; the peak advances only on a strict
    new high. A still-open episode ends at the last point. A seed-row peak
    measures duration from the first trade exit.
    """
    peak, peak_ts = curve[0][1], curve[0][0]
    first_ts = curve[1][0] if len(curve) > 1 else None
    episodes = []
    cur = None
    for ts, e in curve[1:]:
        if cur is not None and e >= peak:
            episodes.append((cur[0], cur[1], cur[2], ts))
            cur = None
        elif cur is not None and e < cur[1]:
            cur[1] = e
        if cur is None and e < peak:
            cur = [peak, e, peak_ts if peak_ts is not None else first_ts]
        if e > peak:
            peak, peak_ts = e, ts
    if cur is not None:
        episodes.append((cur[0], cur[1], cur[2], curve[-1][0]))
    return episodes


@dataclass
class Summary:
    cell: int
    instrument: str
    instrument_type: str
    combo_id: str
    total_trades: int
    filled_trades: int
    na_trades: int
    insufficient_margin_skips: int
    open_at_end: int
    long_disabled: int
    short_disabled: int
    max_margin_required: float | None
    win_rate: float | None
    total_net_pnl: float
    total_costs: float
    max_drawdown: float
    max_drawdown_mtm: float
    max_drawdown_mtm_pct: float
    worst_open_pnl: float | None
    breaches_discarded: int
    sharpe: float | None
    sortino: float | None
    avg_trade_pnl: float | None
    avg_holding_period_hours: float | None
    drawdown_1_pct: float
    drawdown_2_pct: float
    drawdown_3_pct: float
    drawdown_4_pct: float
    drawdown_5_pct: float
    drawdown_6_pct: float
    drawdown_7_pct: float
    drawdown_8_pct: float
    average_drawdown_pct: float
    max_drawdown_duration_hours: float
    avg_drawdown_duration_hours: float


def summarize(result: CellResult, dynamic_sizing: bool) -> Summary:
    cell, rows = result.cell, result.rows
    inst = cell.instrument
    filled = [r for r in rows if r.filled]
    k = len(filled)
    nets = [r.net_pnl for r in filled]

    sharpe = sortino = None
    if k >= 2:
        if dynamic_sizing:
            returns = [r.net_pnl / r.equity_at_entry for r in filled]
        else:
            returns = [n / inst.starting_capital for n in nets]
        mean_r = sum(returns) / k
        sd = math.sqrt(sum((x - mean_r) ** 2 for x in returns) / (k - 1))
        if sd != 0.0:
            sharpe = mean_r / sd
        dd = math.sqrt(sum(min(x, 0.0) ** 2 for x in returns) / (k - 1))
        if dd != 0.0:
            sortino = mean_r / dd

    curve = equity_curve(inst.starting_capital, filled)
    episodes = drawdown_episodes(curve)
    pcts = [(pk - tr) / pk * 100.0 for pk, tr, _, _ in episodes]
    top8 = (sorted(pcts, reverse=True) + [0.0] * 8)[:8]
    durs = [(end - start).total_seconds() / 3600.0 for _, _, start, end in episodes]
    margins = [r.margin_required for r in rows if r.margin_required is not None]
    total_net = sum(nets, 0.0)
    worsts = [r.worst_open_pnl for r in filled if r.worst_open_pnl is not None]

    return Summary(
        cell=cell.number,
        instrument=inst.symbol,
        instrument_type=inst.instrument_type,
        combo_id=cell.combo_id,
        total_trades=len(rows),
        filled_trades=k,
        na_trades=sum(1 for r in rows if r.exit_reason in (NO_DATA_ENTRY, NO_DATA_EXIT)),
        insufficient_margin_skips=sum(1 for r in rows
                                      if r.exit_reason == INSUFFICIENT_MARGIN),
        open_at_end=result.open_at_end,
        long_disabled=result.gated_long,
        short_disabled=result.gated_short,
        max_margin_required=max(margins) if margins else None,
        win_rate=(sum(1 for n in nets if n > 0) / k) if k else None,
        total_net_pnl=total_net,
        total_costs=sum((r.costs.total for r in filled), 0.0),
        max_drawdown=max_drawdown(curve),
        max_drawdown_mtm=max_drawdown(result.mtm_curve),
        max_drawdown_mtm_pct=max_drawdown_pct(result.mtm_curve),
        worst_open_pnl=min(worsts) if worsts else None,
        breaches_discarded=sum(r.breaches_discarded or 0 for r in rows),
        sharpe=sharpe,
        sortino=sortino,
        avg_trade_pnl=(total_net / k) if k else None,
        avg_holding_period_hours=(
            sum((r.exit_ts - r.entry_ts).total_seconds() / 3600.0 for r in filled) / k
            if k else None),
        drawdown_1_pct=top8[0], drawdown_2_pct=top8[1], drawdown_3_pct=top8[2],
        drawdown_4_pct=top8[3], drawdown_5_pct=top8[4], drawdown_6_pct=top8[5],
        drawdown_7_pct=top8[6], drawdown_8_pct=top8[7],
        average_drawdown_pct=sum(pcts, 0.0) / len(pcts) if pcts else 0.0,
        max_drawdown_duration_hours=max(durs) if durs else 0.0,
        avg_drawdown_duration_hours=sum(durs, 0.0) / len(durs) if durs else 0.0,
    )
