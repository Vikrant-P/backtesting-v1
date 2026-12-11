"""CSV output (spec §12): run_config.csv, summary.csv and per-cell trades/equity."""

from __future__ import annotations

import csv
from dataclasses import asdict, fields
from datetime import date, datetime
from pathlib import Path

from backtest_bot.config import Cell, RunConfig
from backtest_bot.engine import CellResult, TradeRow
from backtest_bot.metrics import Summary, equity_curve

NA = "NA"

LEG_FIELDS = ("side", "option_type", "strike", "expiry", "entry_price", "exit_price")

TRADE_COLUMNS = (
    ["combo_id", "instrument", "instrument_type", "direction", "entry_ts", "exit_ts",
     "entry_price", "initial_stop", "final_trailing_stop"]
    + [f"leg{n}_{f}" for n in (1, 2) for f in LEG_FIELDS]
    + ["lots", "quantity", "margin_required", "equity_at_entry", "gross_pnl",
       "brokerage", "stt", "transaction", "sebi", "stamp", "gst", "total_costs",
       "net_pnl", "worst_open_pnl", "exit_reason", "entry_kind", "data_gap_count",
       "total_gap_minutes", "breaches_discarded"]
)

SUMMARY_COLUMNS = [f.name for f in fields(Summary)]

RUN_CONFIG_COLUMNS = [
    "cell", "symbol", "instrument_type", "combo_id", "timeframe", "sma_period", "atr_period",
    "atr_multiplier", "stop_check_timeframe", "days_to_expiry", "hedge_strikes_away",
    "spread_type", "hedge_mode", "hedge_otm_strikes", "hedge_otm_pct",
    "signal_source", "roll_days_before_expiry", "adjustment",
    "force_close_before_days_remain_expiry", "roll_on_force_close", "enable_long_sma_filter",
    "long_sma_filter_period", "enable_long_positions", "enable_short_positions",
    "exit_rule", "ma_type", "entry_mode",
    "use_momentum_filter", "momentum_points", "momentum_method",
    "starting_capital", "lot_size", "contract_multiplier", "margin_pct", "max_lots",
    "start_date", "end_date", "data_lookahead", "max_data_gap_minutes",
    "cost_model_enabled", "re_entry_mode", "dynamic_position_sizing",
    "margin_utilization",
]


def fmt(v) -> str:
    if v is None:
        return NA
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, (datetime, date)):
        return v.isoformat()
    if isinstance(v, float):
        return repr(v)
    return str(v)


def trade_record(cell: Cell, r: TradeRow) -> dict:
    inst = cell.instrument
    rec = {
        "combo_id": cell.combo_id, "instrument": inst.symbol,
        "instrument_type": inst.instrument_type, "direction": r.direction,
        "entry_ts": r.entry_ts, "exit_ts": r.exit_ts, "entry_price": r.entry_price,
        "initial_stop": r.initial_stop, "final_trailing_stop": r.final_trailing_stop,
    }
    legs = r.fill.legs if r.fill is not None else []
    for n in (1, 2):
        leg = legs[n - 1] if len(legs) >= n else None
        exit_px = r.exit_prices[n - 1] if len(r.exit_prices) >= n else None
        rec.update({
            f"leg{n}_side": leg.side if leg else None,
            f"leg{n}_option_type": leg.option_type if leg else None,
            f"leg{n}_strike": leg.strike if leg else None,
            f"leg{n}_expiry": leg.expiry if leg else None,
            f"leg{n}_entry_price": leg.entry_price if leg else None,
            f"leg{n}_exit_price": exit_px,
        })
    c = r.costs
    rec.update({
        "lots": r.lots, "quantity": r.quantity, "margin_required": r.margin_required,
        "equity_at_entry": r.equity_at_entry, "gross_pnl": r.gross_pnl,
        "brokerage": c.brokerage if c else None, "stt": c.stt if c else None,
        "transaction": c.transaction if c else None, "sebi": c.sebi if c else None,
        "stamp": c.stamp if c else None, "gst": c.gst if c else None,
        "total_costs": c.total if c else None, "net_pnl": r.net_pnl,
        "worst_open_pnl": r.worst_open_pnl,
        "exit_reason": r.exit_reason, "entry_kind": r.entry_kind,
        "data_gap_count": r.data_gap_count,
        "total_gap_minutes": r.total_gap_minutes,
        "breaches_discarded": r.breaches_discarded,
    })
    return rec


def run_config_record(cfg: RunConfig, cell: Cell) -> dict:
    inst, p = cell.instrument, cell.params
    return {
        "cell": cell.number, "symbol": inst.symbol, "instrument_type": inst.instrument_type,
        "combo_id": cell.combo_id, **asdict(p),
        "starting_capital": float(inst.starting_capital), "lot_size": inst.lot_size,
        "contract_multiplier": getattr(inst, "contract_multiplier", None),
        "margin_pct": getattr(inst, "margin_pct", None), "max_lots": inst.max_lots,
        "start_date": cfg.start_date, "end_date": cfg.end_date,
        "data_lookahead": cfg.data_lookahead,
        "max_data_gap_minutes": cfg.max_data_gap_minutes,
        "cost_model_enabled": cfg.cost_model_enabled, "re_entry_mode": cfg.re_entry_mode,
        "dynamic_position_sizing": cfg.dynamic_position_sizing,
        "margin_utilization": cfg.margin_utilization,
    }


def _write(path: Path, columns, records) -> None:
    with open(path, "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(columns)
        for rec in records:
            w.writerow([fmt(rec[c]) for c in columns])


def write_run_config(root: Path, cfg: RunConfig, cells: list[Cell]) -> None:
    _write(root / "run_config.csv", RUN_CONFIG_COLUMNS,
           [run_config_record(cfg, c) for c in cells])


def write_cell(root: Path, result: CellResult) -> Path:
    cell = result.cell
    d = root / cell.instrument.folder / cell.folder_name
    d.mkdir(parents=True, exist_ok=False)
    _write(d / "trades.csv", TRADE_COLUMNS, [trade_record(cell, r) for r in result.rows])
    curve = equity_curve(cell.instrument.starting_capital,
                         [r for r in result.rows if r.filled])
    with open(d / "equity.csv", "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["ts", "equity"])
        for ts, eq in curve:
            w.writerow(["" if ts is None else ts.isoformat(), fmt(float(eq))])
    return d


def write_summary(root: Path, summaries: list[Summary]) -> None:
    _write(root / "summary.csv", SUMMARY_COLUMNS, [asdict(s) for s in summaries])


def write_candles(path: Path, candles) -> None:
    """A candle series as CSV (the `series` command): ts is the candle start."""
    with open(path, "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["ts", "open", "high", "low", "close"])
        for i, ts in enumerate(candles.ts):
            w.writerow([ts.isoformat(), fmt(float(candles.open[i])),
                        fmt(float(candles.high[i])), fmt(float(candles.low[i])),
                        fmt(float(candles.close[i]))])


def write_rolls(path: Path, rolls) -> None:
    """The continuous series' contract segments and their adjustment."""
    cols = ["session", "expiry", "old_close", "new_close", "adjustment", "offset",
            "factor", "late"]
    _write(path, cols, [asdict(r) for r in rolls])
