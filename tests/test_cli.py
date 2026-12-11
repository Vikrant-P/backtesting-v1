"""CLI end-to-end: exit codes, dry-run, the output tree, CSV rendering and
determinism across worker counts (spec §10, §12)."""

from __future__ import annotations

import csv
import subprocess
import sys
from datetime import date
from pathlib import Path

import pytest

from backtest_bot.report import RUN_CONFIG_COLUMNS, SUMMARY_COLUMNS, TRADE_COLUMNS
from conftest import Market, make_cfg, write_yaml
from test_engine import FUT, SPOT, D, base_world, drop_at

BIN = Path(sys.executable).parent / "backtest-bot"


def cli(*args, cwd=None):
    return subprocess.run([str(BIN), "run", *map(str, args)], capture_output=True,
                          text=True, cwd=cwd, timeout=120)


def read(path: Path) -> list[dict]:
    with open(path, newline="") as f:
        return list(csv.DictReader(f))


@pytest.fixture
def db(tmp_path):
    m = Market(tmp_path / "market.duckdb")
    return base_world(m, bars={date(2020, 1, 8): drop_at(D(1, 8, 10, 0), 100.5)})


def test_full_run_writes_the_tree(tmp_path, db):
    cfg = write_yaml(tmp_path / "c.yaml", make_cfg(db, FUT))
    r = cli(cfg, "--output-dir", tmp_path / "out")
    assert r.returncode == 0, r.stderr
    root = next((tmp_path / "out").iterdir())
    assert f"output: {root}" in r.stdout
    cell = root / "NIFTY_futures" / "001_tf4h_sma2_atr1_mult1_chk5m_dte7_sigidx_fcbd1_norollfc_nolsma_xatr_masma_entrycross_bothdir"
    trades = read(cell / "trades.csv")
    assert list(trades[0]) == TRADE_COLUMNS
    t = trades[0]
    assert t["entry_ts"] == "2020-01-07T09:15:00" and t["exit_ts"] == "2020-01-08T10:05:00"
    assert t["leg1_side"] == "buy" and t["leg1_entry_price"] == "200.0"
    assert t["leg1_strike"] == "NA" and t["leg2_side"] == "NA"
    assert t["gross_pnl"] == "-250.0" and t["exit_reason"] == "trailing_stop"
    equity = read(cell / "equity.csv")
    assert equity[0] == {"ts": "", "equity": "100000.0"}
    assert equity[1]["ts"] == "2020-01-08T10:05:00"
    summary = read(root / "summary.csv")
    assert list(summary[0]) == SUMMARY_COLUMNS
    assert summary[0]["filled_trades"] == "1" and summary[0]["sharpe"] == "NA"
    assert summary[0]["instrument_type"] == "futures"
    assert summary[0]["cell"] == "1"
    run_cfg = read(root / "run_config.csv")
    assert list(run_cfg[0]) == RUN_CONFIG_COLUMNS
    assert run_cfg[0]["hedge_strikes_away"] == "NA"
    assert run_cfg[0]["cell"] == "1"
    assert run_cfg[0]["cost_model_enabled"] == "true"


def test_dry_run_writes_nothing(tmp_path, db):
    cfg = write_yaml(tmp_path / "c.yaml",
                     make_cfg(db, FUT, {"sma_period": [2, 3], "atr_period": [1, 2]}))
    r = cli(cfg, "--dry-run", "--output-dir", tmp_path / "out")
    assert r.returncode == 0, r.stderr
    assert "cells: 4" in r.stdout
    assert not (tmp_path / "out").exists()


def test_config_problem_exits_2(tmp_path, db):
    cfg = write_yaml(tmp_path / "c.yaml", make_cfg(db, dict(FUT, lot_size=0), workers=0))
    r = cli(cfg)
    assert r.returncode == 2
    assert "2 problem(s)" in r.stderr


def test_missing_database_exits_2(tmp_path):
    cfg = write_yaml(tmp_path / "c.yaml", make_cfg(str(tmp_path / "nope.duckdb"), FUT))
    r = cli(cfg)
    assert r.returncode == 2 and "database does not exist" in r.stderr


def test_coverage_problems_all_listed_exit_2(tmp_path, db):
    cfg = write_yaml(tmp_path / "c.yaml",
                     make_cfg(db, FUT, {"timeframe": ["1h", "4h"]}, end_date=date(2020, 2, 28)))
    r = cli(cfg)
    assert r.returncode == 2
    err = r.stderr
    assert "Startup validation failed" in err
    for needle in ("'1h'", "cash 4h", "cash 5m", "futures table", "future_expiries"):
        assert needle in err, needle


def test_warmup_shortage_is_a_warning(tmp_path, db):
    cfg = write_yaml(tmp_path / "c.yaml", make_cfg(db, FUT, {"sma_period": 5}))
    r = cli(cfg, "--output-dir", tmp_path / "out")
    assert r.returncode == 0
    assert "needs 5 warm-up candles" in r.stderr


def _tree(root: Path) -> dict[str, bytes]:
    return {str(p.relative_to(root)): p.read_bytes() for p in sorted(root.rglob("*.csv"))}


def test_workers_do_not_change_output(tmp_path, db):
    grid = {"sma_period": [2, 3], "atr_period": [1, 2], "atr_multiplier": [1, 0.5],
            "enable_long_sma_filter": [False, True], "long_sma_filter_period": 3}
    outs = []
    for w in (1, 4):
        cfg = make_cfg(db, FUT, grid, workers=w)
        cfg["instrument_list"] = [FUT, SPOT]
        path = write_yaml(tmp_path / f"c{w}.yaml", cfg)
        r = cli(path, "--output-dir", tmp_path / f"out{w}")
        assert r.returncode == 0, r.stderr
        outs.append(_tree(next((tmp_path / f"out{w}").iterdir())))
    assert len(outs[0]) == 2 + 2 * 32   # run_config + summary + trades/equity per cell
    a, b = outs
    assert a == b


def test_cell_numbers_match_summary_rows_and_folders(tmp_path, db):
    cfg = make_cfg(db, FUT, {"sma_period": [2, 3]})
    cfg["instrument_list"] = [FUT, SPOT]
    r = cli(write_yaml(tmp_path / "c.yaml", cfg), "--output-dir", tmp_path / "out")
    assert r.returncode == 0, r.stderr
    root = next((tmp_path / "out").iterdir())
    for row in read(root / "summary.csv"):
        folder = root / f"{row['instrument']}_{row['instrument_type']}" / \
            f"{int(row['cell']):03d}_{row['combo_id']}"
        assert (folder / "trades.csv").exists(), folder
    assert [row["cell"] for row in read(root / "summary.csv")] == ["1", "2", "3", "4"]
