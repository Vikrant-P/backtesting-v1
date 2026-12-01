"""Opt-in oracle check against the original engine on the real database.

Skipped unless RUN_ORACLE=1, the real DuckDB and the original engine are
present. Each case must match the original trade for trade (spec "Checking v1
against the original"). Takes a few minutes.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "compare_with_original.py"
DB = Path("/Volumes/micron1TB/options_data/duckDB/market_data.duckdb")
OLD = Path("/Volumes/micron1TB/Trading/backtesting-sma/.venv/bin/backtest-bot")

pytestmark = [
    pytest.mark.skip(reason="v1 follows the live bot's stop timing since spec changes 11-13 "
                            "and no longer matches the original; it matched at df42513"),
    pytest.mark.skipif(
        os.environ.get("RUN_ORACLE") != "1" or not DB.exists() or not OLD.exists(),
        reason="set RUN_ORACLE=1 (needs the real DB and the original engine)"),
]

CASES = [
    ["--type", "options", "--timeframe", "4h"],
    ["--type", "futures", "--timeframe", "4h"],
    ["--type", "options", "--timeframe", "1h", "--sma", "14", "--mult", "2.5"],
    ["--type", "futures", "--timeframe", "1h", "--sma", "21", "--atr", "14", "--mult", "2",
     "--dte", "7", "--fcbd", "2"],
    ["--type", "options", "--timeframe", "4h", "--sma", "14", "--dte", "7", "--hedge", "2",
     "--lookahead", "5", "--gap", "30", "--short", "false"],
    ["--type", "options", "--timeframe", "4h", "--re-entry", "immediate"],
    ["--type", "futures", "--timeframe", "1h", "--re-entry", "immediate"],
]


@pytest.mark.parametrize("args", CASES, ids=lambda a: " ".join(a))
def test_matches_original(args):
    r = subprocess.run([sys.executable, str(SCRIPT), *args], capture_output=True,
                       text=True, timeout=900)
    assert r.returncode == 0, r.stdout + r.stderr
