# Configuration Reference

A run is described by one YAML file. [`configs/example.yaml`](../configs/example.yaml) is a complete example. The authoritative rules are in [backtest-bot-spec.md](backtest-bot-spec.md) (Configuration Summary, §10, §11).

## Loading rules

- YAML is loaded strictly. Duplicate keys, an empty file or a non-mapping root are errors.
- Unknown keys are rejected everywhere. So is an instrument key that doesn't apply to the block's type (for example `contract_multiplier` on a spot block).
- Types are strict: `true` is not an integer, `"5"` is not a number, and NaN or infinity are rejected. A float field accepts a whole number (`3` means `3.0`).
- Dates must be plain dates (`2021-01-01`). A date-time is rejected.
- Every problem is reported at once, numbered, and the run exits with code **2**.

## Top-level keys

| Key | Required | Default | Notes |
|---|---|---|---|
| `database_path` | yes | | DuckDB file, opened read-only |
| `start_date`, `end_date` | yes | | Backtest window; `start_date` must be before `end_date`. The end date's candles are included |
| `data_lookahead` | yes | | Minutes to look forward for a derivative price (≥ 0). **Use ≥ 1 on the real data:** option and futures minute rows start at 09:16 while cash candles open at 09:15 |
| `max_data_gap_minutes` | yes | | A same-day jump between 5m bars larger than this is a gap (≥ 0). Counted on the trade for review only |
| `cost_model_enabled` | yes | | Zerodha charges on or off |
| `re_entry_mode` | no | `strict_reset` | `strict_reset` or `immediate` |
| `dynamic_position_sizing` | no | `false` | Size lots from equity, with a margin check |
| `margin_utilization` | when sizing is on | | Share of equity usable as margin, 0 < x ≤ 1 |
| `workers` | no | `1` | Parallel sweep threads |
| `instrument_list` | yes | | At least one instrument |
| `parameters` | yes | | The strategy grid |

## Instrument blocks

| Key | Applies to | Required | Notes |
|---|---|---|---|
| `symbol` | all | yes | As in the database, e.g. `NIFTY` |
| `instrument_type` | all | yes | `options`, `futures`, `futures_hedged` or `spot` |
| `starting_capital` | all | yes | Capital base for equity, sizing and returns |
| `lot_size` | all | yes | Lots per trade with sizing off (shares, for spot) |
| `contract_multiplier` | options, futures, futures_hedged | yes | Units per lot (use the lot size for the period tested) |
| `margin_pct` | futures, futures_hedged | yes | Margin as a share of contract value, 0 < x ≤ 1 |
| `max_lots` | all | no | Lot cap with sizing on |

Each (`symbol`, `instrument_type`) pair may appear once. Options, futures, futures_hedged and spot on the same symbol can run together.

`futures_hedged` trades the future and buys a protective option on the futures expiry: a put on LONG, a call on SHORT (spec §7d). Margin per lot is `(margin_pct × future + option premium) × contract_multiplier`.

## The `parameters` grid

Each key takes one value or a list. The engine runs every combination.

| Key | Applies to | Required |
|---|---|---|
| `timeframe` | all | yes: `1h`, `2h`, `4h` or `1d` |
| `sma_period` | all | yes |
| `atr_period` | all | yes |
| `atr_multiplier` | all | yes |
| `exit_rule` | all | no (`trailing_atr`): `trailing_atr`, `close_below_prev_open`, `open_below_prev_close`, `close_below_slow_sma`, `close_below_fast_sma`, `ratchet_close` or `ratchet_low`. The close-based rules are ratcheting stops (the level only moves in the trade's favour), tested per completed signal candle and filled at the next 5m open, with no hard stop (spec §4) |
| `ma_type` | all | no (`sma`): `sma` or `ema`, for the trigger MA and the filter/slow MA (spec §3) |
| `entry_mode` | all | no (`cross`): `cross` waits for the close to cross the line; `state` enters whenever flat and the close is beyond it, like the TradingView strategy (spec §3) |
| `use_momentum_filter` | all | no (`false`): `true` also requires the last `momentum_points` candles (signal candle included) to be rising for a LONG, falling for a SHORT (spec §3) |
| `momentum_points` | all | no (`3`): 2 to 10; used only when the filter is on |
| `momentum_method` | all | no (`strict_closes`): `strict_closes`, `net_closes` or `highs_lows`; used only when the filter is on |
| `stop_check_timeframe` | all | no (`5m`): the candle whose close is tested against the stop, `<N>m` or `<N>h`. A multiple of 5m; `timeframe` must be a whole multiple of it |
| `days_to_expiry` | options, futures, futures_hedged | when one of those instruments is configured |
| `force_close_before_days_remain_expiry` | options, futures, futures_hedged | as above |
| `hedge_strikes_away` | options (credit/debit spreads) | when an options instrument is configured and `spread_type` includes `credit` or `debit` |
| `spread_type` | options | no (`credit`): `credit` = bull put on LONG, bear call on SHORT (ATM sold); `debit` = bull call on LONG, bear put on SHORT (ATM bought). `long_option` = buy the ATM call on LONG, the ATM put on SHORT (one leg, margin = premium; `hedge_strikes_away` not used). A list runs each side by side |
| `hedge_mode` | futures_hedged | when a futures_hedged instrument is configured: `strikes`, `pct` or `stop` |
| `hedge_otm_strikes` | futures_hedged, mode `strikes` | when `hedge_mode` includes `strikes` |
| `hedge_otm_pct` | futures_hedged, mode `pct` | when `hedge_mode` includes `pct` |
| `signal_source` | futures | no (`index`): `index` = signals and stop from the NIFTY index candles; `continuous_future` = from one series stitched from the futures contracts (built in memory from 1-minute closes, spec §3) |
| `roll_days_before_expiry` | futures, `continuous_future` only | no (`8`): the series moves to the next contract at the first session on or after expiry − this many calendar days |
| `adjustment` | futures, `continuous_future` only | no (`add`): `add` shifts each contract by the roll gap (keeps points, so ATR), `ratio` scales it (keeps %) |
| `roll_on_force_close` | futures, options | no (`false`): after a force-close, re-enter the same direction in the next contract (futures) or next expiry (options), carrying the stop over (spec §8). Needs `force_close_before_days_remain_expiry` < `days_to_expiry` |
| `enable_long_sma_filter` | all | no (`false`) |
| `long_sma_filter_period` | all, filter on only | no (`50`) |
| `enable_long_positions` | all | no (`true`) |
| `enable_short_positions` | all | no (`true`) |

- Each instrument expands only the keys that apply to it. For example, `hedge_strikes_away: [2, 4]` doesn't double the futures or spot runs.
- `hedge_mode` picks the option strike for `futures_hedged`:
  - `strikes`: `hedge_otm_strikes` listed strikes out of the money from ATM
  - `pct`: the listed strike nearest `hedge_otm_pct` % out of the money from the entry price
  - `stop`: the listed strike nearest the initial trailing stop

  Each mode keeps only its own value key, so `hedge_mode: [strikes, pct, stop]` × `hedge_otm_strikes: [2, 4]` × `hedge_otm_pct: [1, 2]` gives 5 variants, not 12.
- `roll_days_before_expiry` and `adjustment` are dropped where `signal_source` is `index`.
- `backtest-bot series CONFIG --out DIR` writes every continuous series of the config (signal candles, 5m bars, roll table) to CSV, e.g. to compare with TradingView `NIFTY1!` with back-adjustment on.
- `long_sma_filter_period` is dropped where the filter is off. `enable_long_sma_filter: [false, true]` with `long_sma_filter_period: [50, 200]` gives 3 runs, not 4.
- A combination with both `enable_long_positions` and `enable_short_positions` false is dropped, since it could never trade. `[true, false]` on both gives 3 runs: both directions, long only, short only.
- Lists must be non-empty with no duplicates (`3` and `3.0` count as duplicates).
- Grid keys that no configured instrument uses are ignored.
- `backtest-bot run CONFIG --dry-run` prints the number of cells per instrument without running anything.

`combo_id` lists every applicable parameter, defaults included, in a fixed order, so the id shows what ran, e.g. `tf4h_sma7_atr24_mult3_chk5m_dte14_hedge4_credit_fcbd1_nolsma_xatr_masma_entrycross_bothdir` (options). Tokens: `tf` `sma` `atr` `mult` `chk` (stop-check timeframe) `dte` `sigidx`/`cf<days>_add|ratio` `hedge` `credit|debit|longopt` `fhs`/`fhp`/`fhstop` `fcbd` `rollfc|norollfc` `lsma<N>|nolsma` `xatr|xcpo|xopc|xcss<N>|xcfs|xrcs|xrls` `masma|maema` `entrycross|entrystate` `mom<N>sc|nc|hl` (only when the momentum filter is on) `bothdir|longonly|shortonly`. The ATR tokens are left out when `exit_rule` is not `trailing_atr`. See the spec (§10) for the full table.

## Startup data validation

Before anything runs, for every instrument and every timeframe it uses:

- `cash` must cover the window at the signal timeframe and at `5m`
- options and futures instruments: the derivative table and its expiry table must cover the window; futures_hedged needs both derivative tables and both expiry tables

Every problem is listed, and the run exits with code 2. Too little warm-up history before `start_date` is only a warning: the first signal is delayed.

## Exit codes

| Code | Meaning |
|---|---|
| 0 | Success, including `--dry-run` |
| 2 | Config problem, database can't be opened, or data coverage problem |
| 1 | Runtime failure while running cells |
