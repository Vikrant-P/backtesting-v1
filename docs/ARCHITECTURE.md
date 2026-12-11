# Architecture

The bot replays an SMA-crossover strategy over historical NSE data in DuckDB and simulates trades on options (spreads or a single bought option), futures, futures hedged with a bought option, or the underlying itself. It is a deterministic batch program: a YAML config goes in through `backtest-bot run`, and a tree of CSV files comes out. The strategy rules live in [backtest-bot-spec.md](backtest-bot-spec.md); this page explains how the code is organised.

**The rule that shapes everything:** every decision (SMA, ATR, trailing stop, entry, exit) comes from the underlying's `cash` candles. Option and futures prices are only read to record fills and compute P&L.

## Modules

All code is in `src/backtest_bot/`, one flat package.

| Module | Job |
|---|---|
| `cli.py` | `backtest-bot run CONFIG [--dry-run] [--output-dir DIR]`; `backtest-bot series CONFIG [--out DIR]` exports the continuous futures series. Loads the config, validates the data, runs the sweep and writes the output. Exit codes: 0 success, 2 config or data problem, 1 runtime failure |
| `config.py` | Strict YAML loading (duplicate keys rejected), pydantic models, grid expansion into `Cell`s, `combo_id` |
| `data.py` | Every SQL query. Read-only connection, candle loading, expiry selection, `data_lookahead` price lookups, option anchor and strikes, per-contract minute series for marks |
| `validation.py` | Startup coverage checks for every instrument and timeframe, collected into one error. Warm-up shortage warnings |
| `indicators.py` | ta-lib SMA, filter SMA and ATR. Builds the long and short trigger lines |
| `signals.py` | `detect_crosses` (pure) and `SignalBook`, which owns eligibility, direction gating and re-entry arming for one cell |
| `instruments.py` | One vehicle class per type: `OptionsVehicle` (credit/debit spreads), `LongOptionVehicle` (options with `spread_type: long_option`; `make_vehicle` picks it), `FuturesVehicle`, `SpotVehicle`, `FuturesHedgedVehicle` (future + bought option; picks the strike by `hedge_mode`). Each resolves entry and exit fills and knows its margin per lot, gross P&L and chargeable orders. `marker()` values an open position at a bar close |
| `account.py` | `Account` (equity from realised P&L, with the look-ahead guard) and `size_lots` |
| `costs.py` | Zerodha charges, per order, with the exact rounding rules. Each order names its rate table, so a futures_hedged trade charges each leg at its own market's rates |
| `engine.py` | `run_cell`: the chronological loop for one sweep cell |
| `continuous.py` | The continuous futures series (`signal_source: continuous_future`): mapped contract per session, roll gaps, `add`/`ratio` adjustment from the anchor contract, and candles built in memory from minute-end closes on the stop-check grid |
| `metrics.py` | Equity curve, drawdowns (closed-trade and mark-to-market) and the summary row |
| `report.py` | CSV rendering and writing |
| `sweep.py` | Loads shared data and runs the cells, in parallel threads when `workers > 1` |

## Data flow

```mermaid
graph LR
    YAML[config.yaml] --> CFG[config.py<br/>RunConfig + cells]
    CFG --> VAL[validation.py]
    DB[(DuckDB<br/>read-only)] --> VAL
    DB --> CONT[continuous.py<br/>futures series per<br/>symbol+tf+roll+adj]
    CONT --> SWEEP
    DB --> SWEEP[sweep.py<br/>candles per symbol+tf,<br/>5m bars per symbol]
    CFG --> SWEEP
    SWEEP --> ENGINE[engine.run_cell<br/>per cell]
    ENGINE --> SIG[signals.SignalBook]
    ENGINE --> VEH[instruments vehicle]
    VEH --> DB
    ENGINE --> ACC[account + costs]
    ENGINE --> MET[metrics]
    MET --> REP[report.py]
    REP --> OUT[(output/run_id/)]
```

## The engine loop

`engine.run_cell` makes one pass over the cell's 5m bars. Before the loop, `check_completions` marks the bars that complete a stop-check candle (`stop_check_timeframe`): each mark holds the candle's end and whether it is the date's last. The loop follows the live bot's event order. For each bar:

1. **Open.** If a signal is pending and its entry candle has started, resolve the entry fill and size the position. If the fill can't be resolved, or sizing gives zero lots, record a skip and pick the next signal.
2. **Check.** With a position open: force-close on the last bar of the force-close day; else, on the date's first bar, the session open against the stop (`open_gap`); then, if this bar completes a check candle, that candle's close against the stop. A breach on the date's last check candle is only counted (`breaches_discarded`).
   Under a close-based `exit_rule` the session-open and check-candle tests are skipped. Instead a pending exit armed by an earlier signal candle fills here, at the bar's open, ahead of everything but the force-close.
3. **Ratchet.** (`evaluate`.) Apply every signal candle that has completed by this bar's close: update the highest high or lowest low and tighten the stop. This happens **after** the breach test, so the tighter stop applies from the next check candle. Candles that completed earlier, which happens only after a data hole, are applied before the checks they precede in time. Under a close-based `exit_rule` this step instead ratchets the rule's level (the stop only moves in the trade's favour) on each completed candle (from the entry candle), tests it and arms `pending_exit`; the exit itself happens on the next bar.
4. **Settle.** On an exit, resolve the exit fill, compute P&L and costs, record the result on the account and pick the next signal straight away. With `roll_on_force_close`, a filled force-close instead opens the same direction in the next contract (`try_roll`) with the stop, highest high and lowest low carried over, then carries on to the ratchet and the mark like any open position.
5. **Mark.** With no exit on this bar, value the open position at the bar's close: realised equity plus unrealised gross P&L. Options and futures load each held contract's minute closes once, when the position opens. Marks are buffered on the position and added to `CellResult.mtm_curve` only if the trade settles with P&L. Nothing reads them back during the loop.

Trades settle inside the loop, so the account always knows its realised equity at the next entry. That is what dynamic sizing needs.

`SignalBook.next_signal()` returns the first eligible cross whose entry candle starts after the last skip, or at or after the last exit. It starts at the exit only when its crossover candle completes at the exit (spec §3). It applies warm-up, the window start, `strict_reset` arming and direction gating.

## Look-ahead guarantees

- Entry decisions read SMA, filter SMA and ATR at the **crossover** candle. The entry candle supplies only its open (`Signal` holds these frozen values).
- A signal candle feeds the trailing stop only once it has completed, measured on the 5m clock.
- An exit price found by looking forward (`data_lookahead`) counts towards equity only for entries at or after its matched minute (`Account.equity_at`).
- Each cell's indicator series starts at its own warm-up, so a cell's results never depend on other cells in the grid.
- Mark-to-market values are output only. They never feed a stop, an exit, a fill or sizing (`tests/test_mtm.py::test_marks_do_not_change_trades`).

`tests/test_engine.py` checks the first and last of these directly.

## Parallelism

`sweep.py` loads signal candles once per (symbol, timeframe), using the largest warm-up in that group, then trims them per cell with `data.slice_warmup`. It loads 5m bars once per symbol. Continuous-series cells take both from `continuous.load_all`, built once per (symbol, timeframe, roll days, adjustment) before the sweep. With `workers > 1` the cells run on a thread pool. Each thread gets its own DuckDB cursor, and results come back in cell order, so the output is byte-identical for any worker count. The CLI runs the sweep with `collect=False`: each cell's `trades.csv` and `equity.csv` are written as the cell finishes and only its small `Summary` is kept, so memory stays flat on large sweeps. `summary.csv` is written at the end in cell order, and also after an interrupt or failure, covering the cells that finished.
