"""Run every sweep cell (spec §10), optionally in parallel threads.

Signal candles are loaded once per (symbol, timeframe) with the largest
warm-up in the group, then trimmed to each cell's own warm-up. 5m bars are
loaded once per symbol. Each worker thread uses its own DuckDB cursor.
Results come back in cell order, so output is identical for any worker count.
"""

from __future__ import annotations

import threading
from concurrent.futures import ThreadPoolExecutor

from backtest_bot import data
from backtest_bot.config import Cell, RunConfig
from backtest_bot.engine import CellResult, run_cell
from backtest_bot.instruments import make_vehicle


def run_sweep(con, cfg: RunConfig, cells: list[Cell], on_done=None) -> list[CellResult]:
    groups: dict[tuple[str, str], int] = {}
    for c in cells:
        key = (c.instrument.symbol, c.params.timeframe)
        groups[key] = max(groups.get(key, 0), c.params.warmup_candles)
    frames = {key: data.load_signal_candles(con, *key, cfg.start_date, cfg.end_date, w)
              for key, w in groups.items()}
    bars = {sym: data.load_breach_bars(con, sym, cfg.start_date, cfg.end_date)
            for sym in {c.instrument.symbol for c in cells}}

    local = threading.local()

    def cursor():
        if not hasattr(local, "cur"):
            local.cur = con.cursor()
        return local.cur

    def work(cell: Cell) -> CellResult:
        key = (cell.instrument.symbol, cell.params.timeframe)
        candles = data.slice_warmup(frames[key], cfg.start_date,
                                    cell.params.warmup_candles)
        vehicle = make_vehicle(cell, cursor(), cfg.data_lookahead)
        result = run_cell(cfg, cell, candles, bars[cell.instrument.symbol], vehicle)
        if on_done is not None:
            on_done(result)
        return result

    workers = min(cfg.workers, max(len(cells), 1))
    if workers == 1:
        return [work(c) for c in cells]
    with ThreadPoolExecutor(max_workers=workers) as pool:
        return list(pool.map(work, cells))
