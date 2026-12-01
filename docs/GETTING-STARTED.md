# Getting Started

## Prerequisites

- **Python 3.14** (Homebrew: `brew install python@3.14`)
- **TA-Lib C library**: `brew install ta-lib`
- The market-data DuckDB file. Its schema is in [backtest-bot-spec.md §2](backtest-bot-spec.md#2-data-source)

## Install

```bash
cd backtesting-v1
/opt/homebrew/opt/python@3.14/bin/python3.14 -m venv .venv
.venv/bin/pip install -e ".[dev]"
.venv/bin/backtest-bot --help
```

## Write a config

Copy `configs/example.yaml` and edit it. At minimum, set `database_path`, the window, one instrument and the grid:

```yaml
database_path: /Volumes/micron1TB/options_data/duckDB/market_data.duckdb
start_date: 2021-01-01
end_date: 2024-12-31
data_lookahead: 1
max_data_gap_minutes: 15
cost_model_enabled: true

instrument_list:
  - symbol: NIFTY
    instrument_type: futures
    starting_capital: 500000
    lot_size: 1
    contract_multiplier: 65
    margin_pct: 0.12

parameters:
  timeframe: 4h
  sma_period: [7, 14]
  atr_period: 24
  atr_multiplier: 3.0
  days_to_expiry: 14
  force_close_before_days_remain_expiry: 1
```

See [CONFIGURATION.md](CONFIGURATION.md) for every key.

## Run

```bash
.venv/bin/backtest-bot run my.yaml --dry-run     # validate and count cells
.venv/bin/backtest-bot run my.yaml               # run; writes output/<run_id>/
.venv/bin/backtest-bot run my.yaml --output-dir /somewhere/else
```

The run prints one line per cell as it finishes, then the output path.

## Output

```
output/<run_id>/
  run_config.csv                                ← every cell's full parameter set
  summary.csv                                   ← one row per cell, all metrics
  <symbol>_<instrument_type>/<cell>_<combo_id>/trades.csv
  <symbol>_<instrument_type>/<cell>_<combo_id>/equity.csv
```

- `trades.csv` has one row per signal that tried to open a position. Filled trades have P&L. Skips (`no_data_entry`, `no_data_exit`, `insufficient_margin`) have `NA` in the price and P&L fields.
- A filled trade's `exit_reason` is `trailing_stop` when a check-candle close went beyond the stop, `open_gap` when the session opened beyond it, or `force_close`. `breaches_discarded` counts closes beyond the stop on a day's last check candle. Those aren't acted on, because the market has closed; the next day's open decides.
- `equity.csv` holds equity after each filled trade; the first row is the starting capital.
- `summary.csv` starts with a `cell` column: cell 7 is the `007_…` folder. It includes trade counts, skip counts, win rate, P&L, costs, max drawdown, per-trade Sharpe and Sortino, holding period and drawdown episodes.
- Drawdown comes in two forms. `max_drawdown` and the `drawdown_*` episode columns use equity after each closed trade. `max_drawdown_mtm` / `max_drawdown_mtm_pct` also count the open position, valued at every 5m bar close, so they show how deep a losing trade went before it was stopped out. `worst_open_pnl` in `trades.csv` is each trade's lowest point while open.

Column definitions are in [backtest-bot-spec.md §12](backtest-bot-spec.md#12-metrics--output-csv).

## Common problems

| Symptom | Cause |
|---|---|
| Every entry at 09:15 is `no_data_entry` | `data_lookahead: 0`. Derivative minute rows start at 09:16 |
| `Startup validation failed … expected coverage` | The window runs past the data. Options and futures data run from 2019-02 to 2026-02 |
| `database is locked` | Another process has the DuckDB file open for writing |
| Many `insufficient_margin` rows | With sizing on, equity fell below one lot's margin. A flat account's equity can't recover, so later signals keep skipping unless the price level drops |
