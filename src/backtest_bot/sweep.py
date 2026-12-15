"""Run every sweep cell (spec §10), optionally in parallel threads.

Signal candles are loaded once per (symbol, timeframe) with the largest
warm-up in the group, then trimmed to each cell's own warm-up. 5m bars are
loaded once per symbol. Cells with `signal_source: continuous_future` take
both from an in-memory continuous futures series instead (spec §3), built once
per (symbol, timeframe, roll_days, adjustment). Each worker thread uses its
own DuckDB cursor.
Results come back in cell order, so output is identical for any worker count.
With `collect=False` the results are not kept: `on_done` is the only consumer, so a
large sweep holds one result per worker in memory instead of every cell's result.
"""

from __future__ import annotations

import threading
from concurrent.futures import ThreadPoolExecutor

from backtest_bot import continuous, data
from backtest_bot.config import Cell, RunConfig
from backtest_bot.engine import CellResult, run_cell
from backtest_bot.instruments import make_vehicle


def run_sweep(con, cfg: RunConfig, cells: list[Cell], on_done=None,
              series: dict | None = None, collect: bool = True) -> list[CellResult]:
    data.clear_lookup_cache()  # answers are only valid for this connection's data
    index_cells = [c for c in cells if continuous.series_key(c) is None]
    groups: dict[tuple[str, str], int] = {}
    for c in index_cells:
        key = (c.instrument.symbol, c.params.timeframe)
        groups[key] = max(groups.get(key, 0), c.params.warmup_candles)
    frames = {key: data.load_signal_candles(con, *key, cfg.start_date, cfg.end_date, w)
              for key, w in groups.items()}
    bars = {sym: data.load_breach_bars(con, sym, cfg.start_date, cfg.end_date)
            for sym in {c.instrument.symbol for c in index_cells}}
    if series is None:
        series = continuous.load_all(con, cfg, cells)

    local = threading.local()

    def cursor():
        if not hasattr(local, "cur"):
            local.cur = con.cursor()
        return local.cur

    def work(cell: Cell) -> CellResult | None:
        skey = continuous.series_key(cell)
        if skey is None:
            frame = frames[(cell.instrument.symbol, cell.params.timeframe)]
            cell_bars = bars[cell.instrument.symbol]
        else:
            frame, cell_bars = series[skey].candles, series[skey].bars
        candles = data.slice_warmup(frame, cfg.start_date, cell.params.warmup_candles)
        vehicle = make_vehicle(cell, cursor(), cfg.data_lookahead)
        result = run_cell(cfg, cell, candles, cell_bars, vehicle)
        if on_done is not None:
            on_done(result)
        return result if collect else None

    workers = min(cfg.workers, max(len(cells), 1))
    if workers == 1:
        out = [work(c) for c in cells]
    else:
        with ThreadPoolExecutor(max_workers=workers) as pool:
            out = list(pool.map(work, cells))
    return out if collect else []
