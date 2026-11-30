# backtest-bot (v1)

A backtester for an SMA-crossover strategy with an ATR trailing stop on NSE instruments. It replays historical data from DuckDB and simulates trades on **options spreads**, **futures** or the **underlying (spot)**, then writes CSV trade logs, equity curves and summary metrics.

Every decision (SMA, ATR, trailing stop, entry, exit) comes from the underlying's spot candles. Option and futures prices are read only to record fills and P&L.

v1 is a simpler rewrite of the original engine in `../backtesting-sma`. With sizing and the filter off, it matches the original trade for trade. It adds:

- **Position sizing and margin** for every instrument type. Lots can be fixed, or sized from equity with an `insufficient_margin` check.
- **An optional long-SMA trend filter**.
- **One `parameters` grid** that runs every combination of the values listed.
- **pydantic config validation** that reports every problem at once.
- **Mark-to-market drawdown**: open positions are valued at every 5m bar close, alongside the closed-trade drawdown.

## Quick start

Requires Python 3.14 and the TA-Lib C library (`brew install python@3.14 ta-lib`).

```bash
/opt/homebrew/opt/python@3.14/bin/python3.14 -m venv .venv
.venv/bin/pip install -e ".[dev]"

.venv/bin/backtest-bot run configs/example.yaml --dry-run   # validate, count cells
.venv/bin/backtest-bot run configs/example.yaml             # run → output/<run_id>/
```

## Example config

```yaml
database_path: /Volumes/micron1TB/options_data/duckDB/market_data.duckdb
start_date: 2021-01-01
end_date: 2025-12-31
data_lookahead: 1            # ≥ 1: derivative minute rows start at 09:16
max_data_gap_minutes: 15
cost_model_enabled: true
dynamic_position_sizing: true
margin_utilization: 0.8
workers: 4

instrument_list:
  - symbol: NIFTY
    instrument_type: options
    starting_capital: 300000
    lot_size: 1
    contract_multiplier: 65
  - symbol: NIFTY
    instrument_type: futures
    starting_capital: 500000
    lot_size: 1
    contract_multiplier: 65
    margin_pct: 0.12

parameters:                  # lists expand into every combination
  timeframe: [1h, 4h]
  sma_period: [7, 14]
  atr_period: 24
  atr_multiplier: 3.0
  days_to_expiry: 14
  hedge_strikes_away: 4
  force_close_before_days_remain_expiry: 1
  enable_long_sma_filter: [false, true]
  long_sma_filter_period: 50
```

This config gives 8 cells per instrument, 16 in all. Every key is described in [docs/CONFIGURATION.md](docs/CONFIGURATION.md).

## Output

```
output/<run_id>/
  run_config.csv                                    every cell's full parameter set
  summary.csv                                       one row per cell: trades, skips, win rate,
                                                    P&L, costs, drawdowns (closed-trade and
                                                    mark-to-market), Sharpe/Sortino
  <symbol>_<instrument_type>/<cell>_<combo_id>/trades.csv  one row per signal, filled or skipped
  <symbol>_<instrument_type>/<cell>_<combo_id>/equity.csv  equity after each closed trade
```

Exit codes: `0` success, `2` config or data-coverage problem, `1` runtime failure.

## Tests

```bash
.venv/bin/python -m pytest -q                                      # ~7s, synthetic fixture DBs only
RUN_ORACLE=1 .venv/bin/python -m pytest tests/test_oracle.py -q    # vs the original engine on the real DB (~10 min)
```

`scripts/compare_with_original.py` runs the original engine and v1 on the same single-combo config and diffs every trade field. Use it to check any change to signals, exits, fills or costs.

## Documentation

| Doc | What's in it |
|---|---|
| [docs/backtest-bot-spec.md](docs/backtest-bot-spec.md) | The strategy and engine contract, including how v1 differs from the original engine |
| [docs/GETTING-STARTED.md](docs/GETTING-STARTED.md) | Install, first run, reading the output, common problems |
| [docs/CONFIGURATION.md](docs/CONFIGURATION.md) | Every config key and validation rule |
| [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) | Modules, the engine loop, look-ahead guarantees |
| [docs/TESTING.md](docs/TESTING.md) | Suite layout, the fixture market, the oracle |
| [docs/DEVELOPMENT.md](docs/DEVELOPMENT.md) | Ground rules, adding parameters, metrics or instrument types |
