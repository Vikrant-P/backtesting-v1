# Testing

```bash
.venv/bin/python -m pytest -q                         # whole suite, ~7s
.venv/bin/python -m pytest tests/test_engine.py -q    # one file
```

No test needs the real database. Every test builds a small DuckDB file in `tmp_path`.

## Suite layout

| File | What it covers |
|---|---|
| `test_config.py` | Strict YAML, pydantic validation (all problems at once, strict types, keys per instrument type), grid expansion and collapse, `combo_id`, warm-up, `stop_check_timeframe` rules |
| `test_signals.py` | The bot's `sma_cross` tie rule, crosses with NaN lines, filter "second SMA crossed", `SignalBook` warm-up, `strict_reset` vs `immediate`, re-entry at the exit boundary, skip re-arming, direction gating |
| `test_costs.py` | Per-order charges for each type, worked by hand, including float traps such as `13.725 → 13.73` and `0.47000000000000003` |
| `test_account_metrics.py` | The spec §7c worked example, `max_lots`, the equity look-ahead guard, equity curve, drawdown episode rules |
| `test_engine.py` | Whole-engine scenarios on a hand-built market (below) |
| `test_continuous.py` | The continuous futures series: mapped contract and roll date, `add`/`ratio` chains from the anchor, late-roll fallback, missing sessions, candle grid and minute-end shift, and parity with trading-bot-v4's `build_day` and `mapped_contract` (skipped when `../trading-bot-v4` is absent) |
| `test_mtm.py` | Mark-to-market: futures, options and spot marks worked by hand, carry-forward, `no_data_exit` and open-at-end drop their marks, MTM drawdown, marks never change trades |
| `test_cli.py` | Subprocess runs of the installed `backtest-bot`: output tree and CSV rendering, `--dry-run`, exit code 2 cases, warm-up warning, workers 1 vs 4 byte-identical |
| `test_oracle.py` | Skipped since spec changes 11–13 (see "The oracle") |

## The fixture market (`tests/conftest.py`, `tests/test_engine.py`)

`Market` is a small builder over a writable DuckDB file: `candle`, `flat_candle`, `bars` (a full 09:15–15:25 5m session), `future`, `option`, `ladder`, `expiry`. Call `close()` before the engine opens the file read-only.

The base world in `test_engine.py` is designed so every number can be checked by hand. It uses `sma_period 2`, `atr_period 1` and `atr_multiplier 1`. Every 4h candle has a range of 10, so ATR is exactly 10. A LONG cross on Jan 6 13:15 enters at Jan 7 09:15 at 103 with a stop of 93, which ratchets to 98 and then 101. The module docstring lays out the whole timeline. Scenarios then change a few bars or prices: `open_gap`, first bar open and close, intraday gap, breach test before a same-time ratchet, discarded last-candle breach, a 15m check on a 1h signal (`hourly_world`), re-entry at the exit boundary, force-close, NULL-close lookups, `no_data_entry`/`no_data_exit`, `insufficient_margin`, the `max_lots` cap, spot, options strike selection, the `immediate` re-entry timing fix, look-ahead perturbation, roll after force-close (`roll_world`: carried stop, ratchet at the roll, `beyond_stop` and margin skips) and a continuous-series cell built from futures rows only.

`run_engine(cfg_dict)` validates a config dict and runs every cell in-process.

## The oracle

Up to commit `df42513`, v1 matched the original engine trade for trade (spec changes 1–10). Changes 11–13 make the stop timing, the tie rule and re-entry match the live bot, so v1 now differs from the original by design and `test_oracle.py` is skipped. The script still works against `df42513` (`git worktree add ../v1-df42513 df42513`).

When the changes were made, every trade difference between `df42513` and the new engine on the real DB was traced to one of them. The run covered 2021–2025, futures and spot, 1h and 4h, SMA 7/14, multiplier 1.5/3 and filter off/on, in both re-entry modes. The causes were `open_gap` relabels, first-bar closes, ratchet-after-test, discarded last-candle breaches, and the entries those exits displaced. No difference was left over.

`scripts/compare_with_original.py` writes the same single-combo config in both formats. It runs the original engine (`../backtesting-sma`) and v1 on the real database, maps v1's `leg1_*`/`leg2_*` columns to the original `short_*`/`hedge_*` columns, and diffs every trade field and the summary values. The only normalisation is the intended `no_data_exit` label change. It prints `MATCH` or lists the differences and keeps both outputs.

```bash
.venv/bin/python scripts/compare_with_original.py --type options --timeframe 4h \
    --sma 7 --atr 24 --mult 3 --dte 14 --hedge 4 --fcbd 1 --start 2020-01-01 --end 2024-12-31
```

## Writing tests

- Pure logic goes in the unit files. Behaviour that needs the bar loop goes in `test_engine.py` as a variation of the base world: say in a comment which bar or price you changed and why.
- Derive expected values by hand, never by running the code under test. Where a float total depends on summation order, write it as the same sum of rounded literals the engine computes.
- Don't mock engine internals. Use a fixture DB.
