"""Command line: `backtest-bot run CONFIG [--dry-run] [--output-dir DIR]` and
`backtest-bot series CONFIG [--out DIR]` (export the continuous futures series).

Exit codes: 0 success, 2 config or startup-validation problem, 1 runtime failure.
"""

from __future__ import annotations

import sys
import threading
import time
from collections import Counter
from datetime import datetime
from pathlib import Path

import typer

from backtest_bot import continuous, data, report
from backtest_bot.config import ConfigError, load_config
from backtest_bot.metrics import summarize
from backtest_bot.sweep import run_sweep
from backtest_bot.validation import DataValidationError, validate_coverage, warmup_warnings

SWEEP_DUCKDB_THREADS = 2

app = typer.Typer(add_completion=False, help="SMA-crossover backtesting engine (v1).")


@app.callback()
def _main() -> None:
    """Keeps `run` as an explicit subcommand."""


def _err(msg: str) -> None:
    typer.secho(msg, fg=typer.colors.RED, err=True)


def _new_run_root(output_dir: Path) -> Path:
    run_id = datetime.now().strftime("%Y%m%dT%H%M%S")
    root = output_dir / run_id
    n = 1
    while root.exists():
        root = output_dir / f"{run_id}-{n}"
        n += 1
    root.mkdir(parents=True)
    return root


@app.command()
def run(config: Path = typer.Argument(..., help="YAML run configuration"),
        dry_run: bool = typer.Option(False, "--dry-run",
                                     help="Validate and print the sweep size, run nothing"),
        output_dir: Path = typer.Option(Path("output"), "--output-dir",
                                        help="Where output/<run_id>/ is created")) -> None:
    """Run a backtest sweep."""
    try:
        cfg, cells = load_config(config)
        con = data.connect_readonly(cfg.database_path)
    except ConfigError as e:
        _err(e.render())
        raise typer.Exit(2)
    try:
        validate_coverage(con, cfg, cells)
    except DataValidationError as e:
        _err(str(e))
        raise typer.Exit(2)
    series = continuous.load_all(con, cfg, cells)
    for key, ser in series.items():
        for note in ser.notes:
            typer.echo(f"NOTE continuous series {key[0]} {key[1]} roll{key[2]} "
                       f"{key[3]}: {note}", err=True)
    for w in warmup_warnings(con, cfg, cells, series):
        typer.echo(w, err=True)

    per_inst = Counter(c.instrument.folder for c in cells)
    typer.echo(f"database: {cfg.database_path}")
    typer.echo(f"window: {cfg.start_date} → {cfg.end_date}   re_entry_mode: "
               f"{cfg.re_entry_mode}   dynamic_position_sizing: "
               f"{str(cfg.dynamic_position_sizing).lower()}   workers: {cfg.workers}")
    for inst in cfg.instrument_list:
        typer.echo(f"  {inst.folder}: {per_inst[inst.folder]} cell(s)")
    typer.echo(f"cells: {len(cells)}")
    if dry_run:
        raise typer.Exit(0)

    # The sweep's point lookups are tiny; DuckDB's default of one thread per core on
    # top of `workers` threads only oversubscribes the CPU (startup scans above
    # keep all cores).
    con.execute(f"PRAGMA threads={SWEEP_DUCKDB_THREADS}")
    started = time.monotonic()
    root = _new_run_root(output_dir)
    report.write_run_config(root, cfg, cells)
    lock = threading.Lock()
    done = [0]
    summaries: list = []   # one small Summary per finished cell; results are not kept

    def finish(result) -> None:
        """Runs in the worker as each cell completes: write its files, keep only the
        summary and let the result (trades, mark-to-market curve) be freed."""
        s = summarize(result, cfg.dynamic_position_sizing)
        report.write_cell(root, result)
        with lock:
            summaries.append(s)
            done[0] += 1
            typer.echo(f"[{done[0]}/{len(cells)}] {result.cell.label}: "
                       f"{s.filled_trades} filled, {s.na_trades} NA, "
                       f"{s.insufficient_margin_skips} margin skips, "
                       f"net {s.total_net_pnl:,.2f}")

    def write_summary() -> None:
        # Cell order, whatever order the workers finished in.
        report.write_summary(root, sorted(summaries, key=lambda x: x.cell))

    try:
        run_sweep(con, cfg, cells, on_done=finish, series=series, collect=False)
        write_summary()
    except KeyboardInterrupt:
        write_summary()   # the cells that finished are already on disk
        _err(f"Interrupted — partial output left at {root}")
        raise typer.Exit(1)
    except Exception as e:  # noqa: BLE001 — every runtime failure exits 1 with context
        write_summary()
        _err(f"Run failed: {type(e).__name__}: {e}")
        raise typer.Exit(1)
    finally:
        con.close()
    typer.echo(f"output: {root}")
    typer.echo(f"elapsed: {time.monotonic() - started:.1f}s", err=True)


@app.command()
def series(config: Path = typer.Argument(..., help="YAML run configuration"),
           out: Path = typer.Option(Path("output/series"), "--out",
                                    help="Directory for the CSV files")) -> None:
    """Write every continuous futures series of the config to CSV (spec §3)."""
    try:
        cfg, cells = load_config(config)
        con = data.connect_readonly(cfg.database_path)
    except ConfigError as e:
        _err(e.render())
        raise typer.Exit(2)
    try:
        built = continuous.load_all(con, cfg, cells)
    finally:
        con.close()
    if not built:
        _err("no cell uses signal_source: continuous_future")
        raise typer.Exit(2)
    out.mkdir(parents=True, exist_ok=True)
    for (sym, tf, roll_days, adj), ser in built.items():
        stem = f"{sym}_cf{roll_days}_{adj}"
        report.write_candles(out / f"{stem}_{tf}.csv", ser.candles)
        report.write_candles(out / f"{stem}_5m.csv", ser.bars)
        report.write_rolls(out / f"{stem}_{tf}_rolls.csv", ser.rolls)
        for note in ser.notes:
            typer.echo(f"NOTE {stem}: {note}", err=True)
    typer.echo(f"output: {out}")


if __name__ == "__main__":  # pragma: no cover
    sys.exit(app())
