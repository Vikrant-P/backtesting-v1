# Development Guide

## Setup

```bash
/opt/homebrew/opt/python@3.14/bin/python3.14 -m venv .venv
.venv/bin/pip install -e ".[dev]"
.venv/bin/python -m pytest -q
```

Dependencies are pinned in `pyproject.toml`: duckdb, pandas, TA-Lib, typer, pyyaml, pydantic and pytest. TA-Lib needs the C library (`brew install ta-lib`).

## Layout

```
src/backtest_bot/     the package (see ARCHITECTURE.md for each module)
tests/                pytest suite (see TESTING.md)
scripts/              compare_with_original.py — the oracle diff
configs/example.yaml  reference: every key, commented (valid, but meant to be read)
configs/config.yaml   the config you run
docs/                 spec and guides
```

## Ground rules

- **The spec comes first.** [backtest-bot-spec.md](backtest-bot-spec.md) is the contract. Change it before changing behaviour, and list any departure from the original engine under "Changes from the original engine".
- **Spot decides, derivatives execute.** Nothing in `signals.py` or the engine's stop logic may read an option or futures price.
- **No look-ahead.** Entry decisions use the crossover candle; the entry candle supplies only its open. Add a perturbation test for anything that could leak future data.
- **Match the live bot.** Stop timing, the entry rule and re-entry follow trading-bot-v4 (`chandelier_since_entry`, `sma_cross`; spec §3–§4). The original-engine oracle is retired since spec changes 11–13 (see [TESTING.md](TESTING.md)). After touching signals or the engine, diff a real-DB run against the previous commit and account for every changed trade.
- **All SQL lives in `data.py`.** Bind every value with `?`; table names come only from fixed literals.

## Adding a strategy parameter

1. Add the key to the spec (§10 and the Configuration Summary).
2. `config.py`: add it to `Parameters` (as `_grid(type)`), to `_GRID_KEYS` and to `_APPLIES` for the types it applies to, then to `Params`, including `combo_id` and `warmup_candles` if it affects them.
3. Use it in `indicators.py`, `signals.py` or `engine.py`.
4. `report.py` picks up `Params` fields in `run_config.csv` automatically via `asdict`. Add the column name to `RUN_CONFIG_COLUMNS`.
5. Add tests for validation, expansion and behaviour.

## Adding an instrument type

Subclass `Vehicle` in `instruments.py`. Implement `resolve_entry` (returns an `EntryFill` with legs, expiry, `margin_per_lot` and `units_per_lot`), `resolve_exit`, `gross_pnl` and `cost_orders`. Then register the class in `_VEHICLES`, add its config model to `config.py` and add its rates to `costs.py`.

## Adding a summary metric

Add a field to `metrics.Summary` and compute it in `summarize`. The `summary.csv` columns follow the dataclass field order. Document it in spec §12.

## Conventions

- Python 3.14, `from __future__ import annotations`, type hints on public functions.
- Floats are written with `repr` in CSVs, so keep the arithmetic order stable where the oracle compares values (costs, P&L, stops).
- Commits: one logical change each, with tests.
