# Testing

```bash
.venv/bin/python -m pytest -q                         # whole suite, ~7s
.venv/bin/python -m pytest tests/test_engine.py -q    # one file
RUN_ORACLE=1 .venv/bin/python -m pytest tests/test_oracle.py -q   # vs the original engine, minutes
```

No test needs the real database. Every test builds a small DuckDB file in `tmp_path`.

## Suite layout

| File | What it covers |
|---|---|
| `test_config.py` | Strict YAML, pydantic validation (all problems at once, strict types, keys per instrument type), grid expansion and collapse, `combo_id`, warm-up |
| `test_signals.py` | Sides and tie inheritance, crosses with NaN lines, filter "second SMA crossed", `SignalBook` warm-up, `strict_reset` vs `immediate`, skip re-arming, direction gating |
| `test_costs.py` | Per-order charges for each type, worked by hand, including float traps such as `13.725 → 13.73` and `0.47000000000000003` |
| `test_account_metrics.py` | The spec §7c worked example, `max_lots`, the equity look-ahead guard, equity curve, drawdown episode rules |
| `test_engine.py` | Whole-engine scenarios on a hand-built market (below) |
| `test_mtm.py` | Mark-to-market: futures, options and spot marks worked by hand, carry-forward, `no_data_exit` and open-at-end drop their marks, MTM drawdown, marks never change trades |
| `test_cli.py` | Subprocess runs of the installed `backtest-bot`: output tree and CSV rendering, `--dry-run`, exit code 2 cases, warm-up warning, workers 1 vs 4 byte-identical |
| `test_oracle.py` | Opt-in. Runs `scripts/compare_with_original.py` for several configs |

## The fixture market (`tests/conftest.py`, `tests/test_engine.py`)

`Market` is a small builder over a writable DuckDB file: `candle`, `flat_candle`, `bars` (a full 09:15–15:25 5m session), `future`, `option`, `ladder`, `expiry`. Call `close()` before the engine opens the file read-only.

The base world in `test_engine.py` is designed so every number can be checked by hand. It uses `sma_period 2`, `atr_period 1` and `atr_multiplier 1`. Every 4h candle has a range of 10, so ATR is exactly 10. A LONG cross on Jan 6 13:15 enters at Jan 7 09:15 at 103 with a stop of 93, which ratchets to 98 and then 101. The module docstring lays out the whole timeline. Scenarios then change a few bars or prices: market-open gap, intraday gap, first-bar rule, force-close, NULL-close lookups, `no_data_entry`/`no_data_exit`, `insufficient_margin`, the `max_lots` cap, spot, options strike selection, the `immediate` re-entry timing fix, and look-ahead perturbation.

`run_engine(cfg_dict)` validates a config dict and runs every cell in-process.

## The oracle

`scripts/compare_with_original.py` writes the same single-combo config in both formats. It runs the original engine (`../backtesting-sma`) and v1 on the real database, maps v1's `leg1_*`/`leg2_*` columns to the original `short_*`/`hedge_*` columns, and diffs every trade field and the summary values. The only normalisation is the intended `no_data_exit` label change. It prints `MATCH` or lists the differences and keeps both outputs.

```bash
.venv/bin/python scripts/compare_with_original.py --type options --timeframe 4h \
    --sma 7 --atr 24 --mult 3 --dte 14 --hedge 4 --fcbd 1 --start 2020-01-01 --end 2024-12-31
```

## Writing tests

- Pure logic goes in the unit files. Behaviour that needs the bar loop goes in `test_engine.py` as a variation of the base world: say in a comment which bar or price you changed and why.
- Derive expected values by hand, never by running the code under test. Where a float total depends on summation order, write it as the same sum of rounded literals the engine computes.
- Don't mock engine internals. Use a fixture DB.
