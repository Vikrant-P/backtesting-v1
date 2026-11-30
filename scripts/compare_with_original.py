"""Oracle check: run the original engine (backtesting-sma) and v1 on the same
single-combo config and diff their trades and summary values.

v1 runs with sizing off, the filter off, and the given re-entry mode. Columns
are mapped from v1's leg1_/leg2_ names to the original short_/hedge_ names.
Known, intended differences are normalised (see docs/backtest-bot-spec.md,
"Changes from the original engine"): the `no_data_exit` label.

Usage:
  .venv/bin/python scripts/compare_with_original.py --type options --timeframe 4h \
      --sma 7 --atr 24 --mult 3 --dte 14 --hedge 4 --fcbd 1 \
      --start 2020-01-01 --end 2024-12-31
Exit code 0 when everything matches, 1 otherwise.
"""

from __future__ import annotations

import argparse
import csv
import subprocess
import sys
import tempfile
from datetime import date
from pathlib import Path

import yaml

V1_ROOT = Path(__file__).resolve().parents[1]
OLD_ROOT = Path("/Volumes/micron1TB/Trading/backtesting-sma")
DB = "/Volumes/micron1TB/options_data/duckDB/market_data.duckdb"

# original column -> v1 column
TRADE_MAP = {
    "direction": "direction", "entry_ts": "entry_ts", "exit_ts": "exit_ts",
    "entry_price": "entry_price", "initial_stop": "initial_stop",
    "final_trailing_stop": "final_trailing_stop", "option_type": "leg1_option_type",
    "short_strike": "leg1_strike", "hedge_strike": "leg2_strike",
    "short_price_entry": "leg1_entry_price", "hedge_price_entry": "leg2_entry_price",
    "short_price_exit": "leg1_exit_price", "hedge_price_exit": "leg2_exit_price",
    "quantity": "quantity", "gross_pnl": "gross_pnl", "brokerage": "brokerage",
    "stt": "stt", "transaction": "transaction", "sebi": "sebi", "stamp": "stamp",
    "gst": "gst", "total_costs": "total_costs", "net_pnl": "net_pnl",
    "exit_reason": "exit_reason", "data_gap_count": "data_gap_count",
    "total_gap_minutes": "total_gap_minutes",
}
SUMMARY_COLS = [
    "total_trades", "filled_trades", "na_trades", "open_at_end", "win_rate",
    "total_net_pnl", "total_costs", "max_drawdown", "sharpe", "sortino",
    "avg_trade_pnl", "avg_holding_period_hours", "drawdown_1_pct", "drawdown_2_pct",
    "drawdown_3_pct", "drawdown_4_pct", "drawdown_5_pct", "drawdown_6_pct",
    "drawdown_7_pct", "drawdown_8_pct", "average_drawdown_pct",
    "max_drawdown_duration_hours", "avg_drawdown_duration_hours",
]


def read_csv(path: Path) -> list[dict]:
    with open(path, newline="") as f:
        return list(csv.DictReader(f))


def run(cmd: list[str], cwd: Path) -> None:
    r = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True)
    if r.returncode != 0:
        sys.exit(f"command failed ({r.returncode}): {' '.join(cmd)}\n{r.stdout}\n{r.stderr}")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--type", choices=["options", "futures"], required=True)
    ap.add_argument("--symbol", default="NIFTY")
    ap.add_argument("--timeframe", default="4h")
    ap.add_argument("--sma", type=int, default=7)
    ap.add_argument("--atr", type=int, default=24)
    ap.add_argument("--mult", type=float, default=3.0)
    ap.add_argument("--dte", type=int, default=14)
    ap.add_argument("--hedge", type=int, default=4)
    ap.add_argument("--fcbd", type=int, default=1)
    ap.add_argument("--start", type=date.fromisoformat, default=date(2020, 1, 1))
    ap.add_argument("--end", type=date.fromisoformat, default=date(2024, 12, 31))
    ap.add_argument("--lookahead", type=int, default=1)
    ap.add_argument("--gap", type=int, default=15)
    ap.add_argument("--re-entry", default="strict_reset")
    ap.add_argument("--capital", type=float, default=300000.0)
    ap.add_argument("--multiplier", type=int, default=65)
    ap.add_argument("--long", default="true")
    ap.add_argument("--short", default="true")
    a = ap.parse_args()

    tmp = Path(tempfile.mkdtemp(prefix="oracle-"))
    combo = dict(sma_period=a.sma, atr_period=a.atr, atr_multiplier=a.mult,
                 days_to_expiry=a.dte, hedge_strikes_away=a.hedge,
                 force_close_before_days_remain_expiry=a.fcbd)
    top = dict(database_path=DB, start_date=a.start, end_date=a.end,
               data_lookahead=a.lookahead, max_data_gap_minutes=a.gap,
               cost_model_enabled=True, re_entry_mode=a.re_entry, workers=1)
    longs, shorts = a.long == "true", a.short == "true"
    old_cfg = dict(top, instrument_list=[dict(
        symbol=a.symbol, instrument_type=a.type, timeframe=a.timeframe, **combo,
        lot_size=1, contract_multiplier=a.multiplier, starting_capital=a.capital,
        enable_long_positions=longs, enable_short_positions=shorts)],
        parameter_combinations=[combo])
    v1_params = dict(timeframe=a.timeframe, **combo,
                     enable_long_positions=longs, enable_short_positions=shorts)
    if a.type == "futures":
        v1_params.pop("hedge_strikes_away")
    inst = dict(symbol=a.symbol, instrument_type=a.type, starting_capital=a.capital,
                lot_size=1, contract_multiplier=a.multiplier)
    if a.type == "futures":
        inst["margin_pct"] = 0.12
    v1_cfg = dict(top, instrument_list=[inst], parameters=v1_params)

    (tmp / "old").mkdir()
    (tmp / "old.yaml").write_text(yaml.safe_dump(old_cfg, sort_keys=False))
    (tmp / "v1.yaml").write_text(yaml.safe_dump(v1_cfg, sort_keys=False))
    run([str(OLD_ROOT / ".venv/bin/backtest-bot"), "run", str(tmp / "old.yaml")],
        cwd=tmp / "old")
    run([str(V1_ROOT / ".venv/bin/backtest-bot"), "run", str(tmp / "v1.yaml"),
         "--output-dir", str(tmp / "v1")], cwd=tmp)

    old_root = next((tmp / "old/output").iterdir())
    v1_root = next((tmp / "v1").iterdir())
    old_trades = read_csv(next(old_root.glob(f"{a.symbol}/*/trades.csv")))
    v1_trades = read_csv(next(v1_root.glob(f"{a.symbol}_{a.type}/*/trades.csv")))

    problems = []
    if len(old_trades) != len(v1_trades):
        problems.append(f"row count: original {len(old_trades)}, v1 {len(v1_trades)}")
    for n, (o, v) in enumerate(zip(old_trades, v1_trades), 1):
        o = dict(o)
        if o["net_pnl"] == "NA" and o["exit_reason"] in ("trailing_stop", "force_close"):
            o["exit_reason"] = "no_data_exit"  # intended label change
        for oc, vc in TRADE_MAP.items():
            if o[oc] != v[vc]:
                problems.append(f"trade {n} ({o['entry_ts']}) {oc}: "
                                f"original {o[oc]!r} v1 {v[vc]!r}")
        if len(problems) > 40:
            break

    old_sum = read_csv(old_root / "summary.csv")[0]
    v1_sum = read_csv(v1_root / "summary.csv")[0]
    for col in SUMMARY_COLS:
        if old_sum[col] != v1_sum[col]:
            problems.append(f"summary {col}: original {old_sum[col]} v1 {v1_sum[col]}")

    label = (f"{a.type} {a.timeframe} sma{a.sma} atr{a.atr} mult{a.mult} "
             f"{a.start}→{a.end} {a.re_entry}")
    if problems:
        print(f"MISMATCH {label}: {len(old_trades)} original rows, {len(v1_trades)} v1 rows")
        for p in problems[:40]:
            print("  " + p)
        print(f"  (outputs kept in {tmp})")
        return 1
    print(f"MATCH {label}: {len(v1_trades)} trades, net {v1_sum['total_net_pnl']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
