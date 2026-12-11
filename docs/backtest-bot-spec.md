# Backtesting Bot — Strategy & Implementation Spec

A backtesting engine that replays a price-based trading strategy against historical data stored in DuckDB, simulating entries and exits on options, futures, futures hedged with an option, or spot.

No live orders, no broker or data-provider integration. Output is CSV.

This is the spec for **v1**, a fresh rewrite of the original engine (`backtesting-sma`). Behaviour matches the original except where listed in [Changes from the original engine](#changes-from-the-original-engine).

---

## 1. Core Principle

**All decisions — SMA, ATR, trailing stop, entry and exit — are computed from the underlying's spot price. Orders are simulated on options, futures, futures hedged with a bought option, or spot (the underlying itself as the tradable instrument).**

The derivative is the execution vehicle; its own price never influences a decision. It is read solely to record fills and compute P&L.

Example (Nifty 50):

```
09:15   spot 24600   SMA14 24750     → no signal (below SMA)
13:15   spot 24800   SMA14 24780     → close crossed above SMA → LONG signal
                                     → open bull put spread on NIFTY options
                                       (bull call spread with spread_type: debit,
                                        a bought ATM call with spread_type: long_option)
                                     → trail stop computed from NIFTY spot = 24650
                                     → hold until NIFTY spot breaches 24650
```

---

## 2. Data Source

**Database:** DuckDB, `market_data`

### Schema

#### `cash` — underlying spot OHLCV

```sql
CREATE TABLE cash (
  symbol     VARCHAR,
  timeframe  VARCHAR,
  ts         TIMESTAMP,
  open       DOUBLE,
  high       DOUBLE,
  low        DOUBLE,
  "close"    DOUBLE NOT NULL,
  volume     DOUBLE,
  vix_close  DOUBLE,
  PRIMARY KEY (symbol, timeframe, ts)
);
```

| Column | Type | Notes |
|---|---|---|
| `symbol` | VARCHAR | Underlying, e.g. `NIFTY` |
| `timeframe` | VARCHAR | Candle timeframe: `1m`, `1hr`, `2h`, `4h`, `1d`, ... **`5m` will be added** for the stop-breach check (§4) |
| `ts` | TIMESTAMP | Candle open time, naive IST |
| `open` / `high` / `low` / `close` | DOUBLE | OHLC. **Source of every decision** — SMA, ATR, crossover, trailing stop |
| `volume` | DOUBLE | Not used |
| `vix_close` | DOUBLE | Not used |

The **only** table with a `timeframe` column. Signal-timeframe candles and `5m` breach-check candles both come from here, differing only by the `timeframe` filter.

#### `options` — option prices

```sql
CREATE TABLE options (
  symbol       VARCHAR,
  ts           TIMESTAMP,
  expiry       DATE,
  option_type  ENUM('CALL', 'PUT'),
  strike       DOUBLE,
  "close"      DOUBLE,
  oi           BIGINT
);
```

| Column | Type | Notes |
|---|---|---|
| `symbol` | VARCHAR | Underlying, e.g. `NIFTY` — not a contract symbol |
| `ts` | TIMESTAMP | Minute timestamp, naive IST. **1-minute data only** — no `timeframe` column |
| `expiry` | DATE | Contract expiry |
| `option_type` | ENUM | `CALL` or `PUT` (uppercase) |
| `strike` | DOUBLE | Strike price |
| `close` | DOUBLE | Option premium. **The only price available** — no open/high/low, no bid/ask |
| `oi` | BIGINT | Open interest. Not used |

A contract is identified by `(symbol, expiry, option_type, strike)`; a price point by that plus `ts`. Available strikes are discovered by querying this table for a given `(symbol, expiry, ts)` — there is no strike-step rule (§6).

Sample rows:

```
symbol │ ts                  │ expiry     │ option_type │ strike  │ close  │ oi
NIFTY  │ 2019-02-11 09:16:00 │ 2019-02-14 │ CALL        │ 10600.0 │ 306.95 │ 0
NIFTY  │ 2019-02-11 09:16:00 │ 2019-02-14 │ CALL        │ 10800.0 │ 116.0  │ 0
```

#### `futures` — futures prices

```sql
CREATE TABLE futures (
  symbol          VARCHAR,
  ts              TIMESTAMP,
  expiry          DATE,
  "close"         DOUBLE,
  implied_future  DOUBLE
);
```

| Column | Type | Notes |
|---|---|---|
| `symbol` | VARCHAR | Underlying, e.g. `NIFTY` |
| `ts` | TIMESTAMP | Minute timestamp, naive IST. **1-minute data only** |
| `expiry` | DATE | Contract expiry |
| `close` | DOUBLE | Futures price. **The only price available** |
| `implied_future` | DOUBLE | Not used |

A contract is identified by `(symbol, expiry)`.

A row's `ts` is the **end** of its minute: the `09:16` row is the close of the 09:15–09:16 minute, and a session runs `09:16`–`15:30`. A fill at a decision time `t` therefore uses the row stamped `t`, the price at that moment. The continuous series (§3 "Signal source") shifts each row back one minute so that bars are stamped by their start, like `cash`.

Sample rows:

```
symbol │ ts                  │ expiry     │ close    │ implied_future
NIFTY  │ 2019-02-01 09:16:00 │ 2019-02-28 │ 10875.05 │ 10871.35
NIFTY  │ 2019-02-01 09:17:00 │ 2019-02-28 │ 10883.05 │ 10879.05
```

#### `option_expiries` / `future_expiries` — valid expiry dates

```sql
CREATE TABLE option_expiries (symbol VARCHAR, expiry DATE);
CREATE TABLE future_expiries (symbol VARCHAR, expiry DATE);
```

| Column | Type | Notes |
|---|---|---|
| `symbol` | VARCHAR | Underlying |
| `expiry` | DATE | A valid expiry date for that underlying |

Used for expiry selection (§6, §7) — pick the nearest `expiry` at least `days_to_expiry` calendar days from the entry date. `option_expiries` contains both weekly and monthly expiries where applicable.

#### SQL note

`close` is a reserved word — quote it as `"close"` in every query. `open`, `high` and `low` are safer but should be quoted consistently for the same reason.

### Coverage

- Spot (`cash`): 2015 → present.
- Options and futures: 2020 → present.

Backtest windows are expected to start from 2020 onward when options or futures instruments are present. **Spot-only backtests may start at cash-table coverage (2015 onward)**, subject to warm-up needs (§11) and per-symbol coverage validation. Mixed configs (spot + any derivative instrument) remain bounded by whichever derivative instruments are present. Spot history before `start_date` is still used for indicator warm-up (§11).

### Unused columns

`vix_close`, `oi` and `implied_future` are present in the data but **not used** anywhere in this spec. Documented here so they aren't mistaken for wired-in inputs.

### Timestamps

All `ts` values are treated as **naive IST**. No timezone conversion is performed anywhere in the engine.

### Symbol convention

`cash.symbol`, `options.symbol` and `futures.symbol` share one convention (e.g. `NIFTY` in all three). Contracts are identified by `(symbol, expiry, strike, option_type)` for options and `(symbol, expiry)` for futures.

### Startup validation

Before any run starts, validate for every configured instrument and every `timeframe` in the parameter grid (§10):

- rows exist in `cash` at that signal timeframe **and** at `5m`, covering `start_date`–`end_date`. Futures cells with `signal_source: continuous_future` read no `cash` rows, so this check is skipped for them. Their series needs `future_expiries` to reach past `end_date + roll_days_before_expiry`
- for `options`/`futures` instruments (per `instrument_type`): rows exist in the derivative table covering the same range, and the relevant expiry table has entries covering the range. `futures_hedged` instruments check **both** derivative tables and **both** expiry tables (§7d). **Spot instruments check `cash` only** — no derivative-table or expiry-table validation applies
- every signal timeframe is `1d` or a whole multiple of 5m
- every `stop_check_timeframe` fits every signal timeframe in the grid (§4). This is checked with the config, before the database is opened
- warm-up history before `start_date` (§11) is checked too, but a shortage is only a **warning** that delays the first eligible signal, never a failure

On failure, abort before any run starts with one message listing every problem found (not just the first) — rather than discovering it partway through a long sweep.

### Fill price

`options` and `futures` carry only `close` (no bid/ask). **All simulated fills use `close`.** No slippage is modeled. This is a known simplification.

### Timestamp lookup — `data_lookahead`

Decision timestamps (e.g. a 4h candle's open) may not land on an available 1-minute row in `options`/`futures`. Lookup logic:

1. Try an **exact timestamp match**.
2. If absent, look **forward** up to `data_lookahead` minutes (config: `0`, `1`, `5`, ...) for the nearest available row.
3. If still absent: **skip the trade.** Record it in the trade log with price fields as `NA` and a reason code — every signal appears in the report, filled or not.

`data_lookahead` is a single global config value in minutes, applied to every options/futures price lookup, on both entry and exit.

Lookup details:

- The window `[ts, ts + data_lookahead]` is inclusive at both ends.
- The **first** row in the window decides. If its `close` is `NULL`, the lookup is a skip, even when a later row in the window has a price.
- **Options entry** uses one anchor minute for both legs (or the single leg of a long option). The anchor is the earliest minute in the window with any non-`NULL` close for that `(symbol, expiry, option_type)`. Strikes are the distinct strikes with a non-`NULL` close at the anchor. Every leg is priced at the anchor.
- **Options exit** looks up each leg independently over the full window, the sold leg first. The two legs can match different minutes.
- The matched minute of each exit lookup is kept: the latest of them is the trade's **exit fill timestamp**, used by the equity look-ahead guard (§7c).

**Entry-side failure** → signal skipped, reason `no_data_entry`, no position opened. Skipped signals do not block a later fresh cross.

**Exit-side failure** → the trade is skipped and closed out in the report, reason `no_data_exit`, exit price and net P&L recorded as `NA`. The position is treated as terminated for engine purposes (no further tracking), and the trade contributes nothing to the equity curve, sizing (§7c) or metrics. `NA` trades are counted and reported separately so an implausible skip rate is visible rather than silent.

---

## 3. Signal Generation

### Timeframe

- The signal timeframe is a **parameter-grid key** (`timeframe`, §10), so one config can test several timeframes per instrument (e.g. `[1h, 4h]`).
- **Validation:** `1d` or any `<N>m` / `<N>h` that is a whole multiple of the 5m base bars (`15m`, `30m`, `1h`, `90m`, `4h`), and a whole multiple of every `stop_check_timeframe` in the grid (§4). The run aborts at startup otherwise. Spellings are normalised (`60m` → `1h`). `cash` must hold candles under that `timeframe` label (§2).
- Read from `cash` at that `timeframe`, filtered by `symbol`, unless the cell uses the continuous futures series (below).
- Historical candles in `cash` are complete by construction, so there is no in-progress candle to drop (unlike a live feed).

### Signal source — `signal_source` (futures only)

`signal_source` is a grid key for `futures` instruments (§10). It decides which price series drives the signals, the ATR stop, the stop checks and the session-open check:

- **`index`** (default): the `cash` candles and 5m bars, as everywhere else in this spec.
- **`continuous_future`**: one series stitched from the futures contracts. It follows the live bot's continuous futures series (trading-bot-v4 DATA-10, decision D24). It is built in memory when the run starts and never written to the database.

Fills, P&L, margin and mark-to-market are unchanged: they always use the traded contract's raw prices (§7).

**Mapped contract.** On each session date `d`, the series uses the nearest expiry in `future_expiries` whose roll date, `expiry − roll_days_before_expiry` calendar days, is after `d`. The series therefore moves to the next contract at the first session on or after the roll date. It changes only between sessions, so every candle comes from one contract. The traded contract is chosen separately (§7, `days_to_expiry`) and can be a different expiry.

**Roll gap.** At each session where the mapped contract changes, `old_close` and `new_close` are the closes of the old and new contracts at the last row of the previous session. If either contract has no row in that session, its last row at or before that minute is used. Such a roll is reported as late.

**Adjustment** (`adjustment`, default `add`):

- `add`: each contract's prices are shifted by a constant offset. At a roll, the new contract's offset is `old series price − new_close`, so the series continues from the old contract's last price.
- `ratio`: each contract's prices are scaled by a constant factor. At a roll, the new factor is `old series price ÷ new_close`.

**Anchor.** The contract mapped on `start_date` has offset 0 (factor 1): its series prices are its raw prices. Warm-up history before it is back-adjusted, and later contracts are forward-adjusted. A different anchor shifts (`add`) or scales (`ratio`) the whole series by a constant. That changes no SMA cross, no breach test and no exit, only the price levels reported in `trades.csv`. Raw stitching is never used: the roll gap (often over 100 points on NIFTY) would fake crosses, ATR spikes and stop exits.

**Candles.** The `futures` table holds only 1-minute closes, so every minute becomes a bar with open = high = low = close.

- Each row is shifted back one minute, so bars are stamped by their start (§2).
- Candles follow the same grid as the stop-check candles (§4) and the live bot's candle builder (trading-bot-v4 CANDLE-2): boundaries at `09:15 + k × interval`, `15:30` and midnight. A `1h` series has candles at 09:15, 10:15, …, 15:15–15:30; a `4h` series has 09:15–13:15 and 13:15–15:30; `1d` is the whole session.
- Each candle has open = the first minute's close, high/low = the highest/lowest minute close, close = the last minute's close. A date with no futures rows has no candles.
- The 5m bars used by the stop checks are built the same way, with a 5-minute interval.

Because there are no true highs and lows, candle ranges and ATR are slightly smaller than the live bot's, which builds candles from real 1-minute OHLC bars. Stops are therefore slightly tighter.

**Warm-up** comes from the series itself, back-adjusted (§11). Futures data starts in February 2019.

### Trigger lines

Every entry signal is a candle close crossing a **trigger line** on the signal timeframe:

- `SMA` = SMA(`sma_period`) of close.
- `FILTER_SMA` = SMA(`long_sma_filter_period`) of close — only when `enable_long_sma_filter` is `true` (§10).

| | Long trigger line | Short trigger line |
|---|---|---|
| Filter off (default) | `SMA` | `SMA` |
| Filter on | `max(SMA, FILTER_SMA)` | `min(SMA, FILTER_SMA)` |

With the filter on, a LONG needs the close above **both** SMAs and a SHORT needs it below **both**. The signal fires on the candle where that **becomes** true — whichever of the two SMAs is crossed second. Already being above both is not enough; it has to become true on that candle. With the filter off, both lines are the plain SMA: the original SMA-crossover strategy, unchanged.

### Moving-average type — `ma_type`

`ma_type: sma` (default) computes the trigger MA and the filter/slow MA as simple moving averages. `ema` computes both as exponential moving averages (TA-Lib `EMA`, seeded with the SMA of the first `period` closes). The key names stay `sma_period` and `long_sma_filter_period`. Everything that uses those lines (trigger lines, `close_below_fast_sma`, `close_below_slow_sma`) uses the chosen type. An EMA takes longer to settle than an SMA of the same period; warm-up (§11) is unchanged.

### Entry mode — `entry_mode`

`cross` (default) is the original rule above: the signal fires on the candle where the close **becomes** beyond the trigger line, with `re_entry_mode` governing re-entry after an exit.

`state` is the TradingView "MR System" entry: while flat, every candle that closes beyond its trigger line (`close > long_line` for LONG, `close < short_line` for SHORT) is a signal, whether or not it just crossed. `re_entry_mode` does not apply. After an exit the strategy is flat from the exit onward, so the first candle that can signal is one that **completes after** the exit: its entry candle starts strictly after the exit. (With a close-based exit at an open, that candle is the one that starts at the exit.) A signal while a position is open is ignored, never a reversal. The gated-signal counters are not kept in this mode.

### Momentum filter — `use_momentum_filter`, `momentum_points`, `momentum_method`

Off by default. When on, a signal also needs the last `momentum_points` candles (N, 2 to 10) to be moving in the trade's direction: rising for a LONG, falling for a SHORT. It is read on the **signal candle**, so the last point is the signal candle itself (the candle right before the entry candle): no look-ahead.

| `momentum_method` | LONG needs (SHORT is the mirror) |
|---|---|
| `strict_closes` (default) | every close above the one before it: `close[i-2] < close[i-1] < close[i]` for N = 3 |
| `net_closes` | `close[i] > close[i-N+1]`: only the ends of the window are compared |
| `highs_lows` | every high **and** every low above the one before it (the strictest) |

A candle with fewer than N points before it fails. It applies in both `entry_mode`s. A cross (or state candle) that fails the filter is simply not a signal: the candle-based re-entry arming of `strict_reset` is unaffected, so the next signal after the arming candle can still enter. `momentum_points` and `momentum_method` are only used when the filter is on (§10).

### Entry conditions

| Direction | Condition | Options action | Futures action | Spot action |
|---|---|---|---|---|
| Long | Close crosses **above** the long trigger line | Open **bull put spread** (credit), **bull call spread** (debit) or **buy an ATM call** (long_option), §6 | **Buy** futures contract | **Buy** |
| Short | Close crosses **below** the short trigger line | Open **bear call spread** (credit), **bear put spread** (debit) or **buy an ATM put** (long_option), §6 | **Short** futures contract | **Short** |

- The rule is the live bot's `sma_cross` (trading-bot-v4). On candle `t`:
  - **LONG:** `close[t-1] <= long_line[t-1]` and `close[t] > long_line[t]`
  - **SHORT:** `close[t-1] >= short_line[t-1]` and `close[t] < short_line[t]`
- A close **exactly on the line** counts as "not above" for LONG and "not below" for SHORT. So closes above, on, and then above the line give a LONG on the third candle. Landing on the line is never a cross by itself.
- Both line values must be non-`NaN` on both candles. If price is already on one side at the start of the evaluation window, no signal fires until an actual cross occurs.
- LONG and SHORT can never fire on the same candle — a close can't be above `max(SMA, FILTER_SMA)` and below `min(SMA, FILTER_SMA)` at once.
- A cross on the last candle of the data is dropped: there is no next candle to enter on.
- **Entry is taken at the next candle's open** after the crossing candle closes. "Next candle" means the next row in the data (which may be the next trading day's first candle), never timestamp arithmetic.
- Whether a signal actually opens a position depends on the eligibility and re-entry rules below.

Example (`4h` timeframe, filter off):

```
2020-01-01 09:15   O=100  H=150  L=90   C=140   SMA14=130   → close (140) > SMA (130): CROSSOVER CANDLE
2020-01-01 13:15   O=142  H=152  L=123  C=153   SMA14=143   → ENTRY at this candle's open (142)
```

The cross is detected on the 09:15 close; the position opens at 13:15's **open** (142), not at 09:15's close (140).

Example (`4h` timeframe, `sma_period: 7`, filter on with `long_sma_filter_period: 50`):

| Candle | Close | SMA(7) | SMA(50) | Long trigger line | Result |
|---|---|---|---|---|---|
| 1 | 24,600 | 24,550 | 24,700 | 24,700 | Above SMA(7) but below SMA(50): no signal |
| 2 | 24,750 | 24,580 | 24,705 | 24,705 | Now above both — crossed above the long trigger line → **LONG**, entered at candle 3's open |

### Entry candle exclusion — no look-ahead

At the moment of entry (13:15:00), the entry candle's high, low and close do not yet exist. Therefore:

> **All indicator values used for an entry decision — SMA, FILTER_SMA, ATR, and the initial stop — are computed from candles up to and including the crossover candle. The entry candle is excluded.**

Concretely: `ATR`, `SMA` and `FILTER_SMA` are read at the crossover candle's index, never at the entry candle's index. Naively computing indicators across the full frame and reading the entry candle's row injects look-ahead bias and inflates results.

The entry candle **is** included later, once it has closed, in `highest_high_since_entry` / `lowest_low_since_entry` for the trailing-stop ratchet (§4). Excluded at entry; included in every ratchet thereafter.

### Entry reference price

`entry_price` for all stop mathematics is the **underlying's** entry-candle open (142 in the example above) — never an option or futures fill price. Option/futures prices are recorded for P&L only. With `signal_source: continuous_future`, the "underlying" is the continuous series, so `entry_price` and every stop level are series prices.

### Options/futures price at entry

`options` and `futures` hold only `close`, but at 1-minute resolution the close of the minute bar at the entry timestamp is an acceptable proxy for the fill. Resolved via the `data_lookahead` rule (§2).

### Eligibility

A signal opens a position only when all of these hold:

- **Flat.** The instrument has no open position (§5). Signals while a position is open are ignored in both directions and are never acted on later.
- **Warmed up and in the window.** The crossover candle is at or after `start_date` and has full warm-up history behind it (§11).
- **Direction enabled.** `enable_long_positions` / `enable_short_positions` (grid keys, §10, default `true`). A signal in a disabled direction is ignored, counted (`long_disabled` / `short_disabled`) and never fires later. It doesn't affect re-entry arming.
- **Re-entry allows it** (below).

A signal that passes these checks can still be skipped at entry: `no_data_entry` if its prices can't be resolved (§2), or `insufficient_margin` if dynamic sizing finds less than one lot (§7c).

### Re-entry

`re_entry_mode` (top-level, default `strict_reset`) decides which signal may open the next position after an exit:

- **`immediate`:** the first signal whose crossover candle completes at or after the exit, in either direction.
- **`strict_reset`:** after a LONG exits, the strategy is **unarmed** until a candle that starts after the exit closes strictly **below the long trigger line**. After a SHORT exits, until one closes strictly **above the short trigger line**. That arming candle's own signal (if any) is ignored; the next signal after it fires, in either direction. With the filter off this means "price must close back across the SMA, then cross again".
- **After a skipped entry** (`no_data_entry`, `insufficient_margin`): armed again immediately in both modes. A skip never opened a position, so there is nothing to reset from.

Precise selection rule, used by both modes: after an exit at `exit_ts`, the next position comes from the first cross (in candle order) whose **entry candle starts at or after `exit_ts`** and which passes eligibility. An entry candle starting exactly at `exit_ts` qualifies only when its crossover candle completes at `exit_ts`, i.e. both candles are on the same date. The live bot tests the stop before it evaluates a signal candle that ends at the same moment. So a breach on the check candle ending 13:15 exits, and a cross on the signal candle ending 13:15 enters at the 13:15 open. A cross on the previous day's last candle completed while the position was still open. It does not enter after an `open_gap` exit at today's open. For `strict_reset`, the arming candle must also start strictly after `exit_ts`, come before the crossover candle, and close strictly beyond the trigger line (an exact tie does not arm). After a skip or a direction-disabled signal, the next candidate's entry candle must start after the skipped signal's entry candle. Direction-disabled signals are counted only while flat and armed.

The engine picks the next signal as soon as the account is flat (straight after an exit or a skip), so every entry opens on its own entry candle's first 5m bar.

Example (filter off): a LONG is stopped out while price is still above the SMA, then a candle closes below the SMA.

- `immediate`: that cross down → **SHORT**.
- `strict_reset`: that candle only arms the strategy. The next cross — usually price going back above the SMA → **LONG** — fires.

With the filter on, `strict_reset` after a LONG arms on a close below `max(SMA, FILTER_SMA)`. In an uptrend a dip below `SMA` is enough, and the next close back above both SMAs re-enters LONG.

---

## 4. Exit

`exit_rule` selects the exit; exactly one is active per cell. `trailing_atr` (default) is the stop described in the rest of this section. The other six are close-based and are described under "Exit rules" at the end of the section.

| `exit_rule` | Exit when (LONG; SHORT is the mirror) | `exit_reason` |
|---|---|---|
| `trailing_atr` | a check-candle close is below the ATR trailing stop | `trailing_stop`, `open_gap` |
| `close_below_prev_open` | `close < open` of the previous candle | `close_lt_prev_open` |
| `open_below_prev_close` | `open < close` of the previous candle | `open_lt_prev_close` |
| `close_below_slow_sma` | `close <` the slow MA (`long_sma_filter_period`) | `close_lt_slow_ma` |
| `close_below_fast_sma` | `close <` the trigger MA (`sma_period`) | `close_lt_fast_ma` |
| `ratchet_close` | `close <` the highest close since entry (lowest, for SHORT) | `close_stop` |
| `ratchet_low` | `close <` the highest candle low since entry (the lowest high, for SHORT) | `low_stop` |

### ATR trailing stop (Chandelier Exit)

### Formula

```
Long:
  new_stop      = highest_high_since_entry - (ATR × multiplier)
  trailing_stop = max(previous_stop, new_stop)

Short:
  new_stop      = lowest_low_since_entry + (ATR × multiplier)
  trailing_stop = min(previous_stop, new_stop)
```

- Uses candle **highs/lows** (standard Chandelier Exit convention), not closes.
- **Initial stop at entry:** `entry_price ∓ (ATR × multiplier)`, where both `entry_price` (underlying's entry-candle open) and `ATR` (as of the crossover candle) follow §3.
- `highest_high_since_entry` / `lowest_low_since_entry` start at −∞ / +∞. They include the entry candle once it closes, and **ratchet only on completed signal-timeframe candles**, each with that candle's own ATR. The stop never loosens. A candle whose ATR is `NaN` changes nothing.
- This is the live bot's `chandelier_since_entry` stop. The ATR is Wilder's, `talib.ATR(high, low, close, atr_period)` on signal-timeframe candles. True range uses the previous candle's close, also across sessions.
- ATR period and multiplier are grid keys (§10).
- Indicators computed with **ta-lib**; other libraries fine elsewhere.
- **Indicator window:** the bot computes each candle's ATR from at most the last `indicator_window_candles` (default 500) signal candles. The backtester uses its whole loaded series, starting `warmup_candles` before `start_date` (§11). The two agree whenever the series is shorter than the window. Beyond 500 candles, Wilder smoothing has shrunk the start-up difference by `((atr_period − 1)/atr_period)^476`, about 2·10⁻⁹ for `atr_period 24`. The window is therefore not modelled. What still differs near `start_date` is the warm-up length: 72 candles here, against up to 500 in the bot.

### Dual-timeframe evaluation

The stop **level** and the stop **check** run on different timeframes:

| Concern | Timeframe | Rationale |
|---|---|---|
| ATR calculation | Signal timeframe (e.g. 4h) | A 5-min ATR gives a stop ~10× tighter — instant stop-outs |
| `highest_high` / `lowest_low` since entry | Signal timeframe (e.g. 4h) | Stop level ratchets slowly and predictably |
| **Breach check** | **`stop_check_timeframe` candle close** (default `5m`) | Waiting for a 4h close would delay exits by 2–3 hours |

**Net effect: a slow-moving stop level, checked frequently.** The timing below matches the live bot (trading-bot-v4, stop type `chandelier_since_entry`).

### Stop-check candles — `stop_check_timeframe`

- A grid key (§10), default `5m`. Written `<N>m` or `<N>h` (`5m`, `15m`, `30m`, `1h`, …).
- It must be a whole multiple of the 5m base bars. `1m` would need 1-minute bars, which the engine does not load. The signal `timeframe` must be a whole multiple of it, so every signal-candle boundary is also a check-candle boundary. A `1d` candle spans the whole session, and its ends are always check boundaries, so any check interval up to a session fits it.
- Check candles are built from the 5m bars on the same grid as the signal candles. Boundaries fall at 09:15 + k × interval, plus 15:30 (market close) and midnight. A candle never spans midnight or the close, and a candle with no bars does not exist. OHLC is the first open, the highest high, the lowest low and the last close; only the close is tested.
- A check candle **completes on its last bar**: the next bar is in a later check candle, on another date, or there is no next bar. Its **end** is the grid boundary, which is also the exit timestamp of a breach.
- It is the **date's last check candle** when it ends at 15:30 or holds the date's last bar.

### Bar-by-bar mechanics

The bar series is the `5m` cash bars from `start_date` through `end_date`. A bar with timestamp `ts` closes at `ts + 5 min`. Trading days are the dates present in this series; there is no holiday calendar.

**Signal candle completion.** A signal candle completes at the next candle's `ts` when that candle is on the same date (a 09:15 4h candle completes at 13:15). Otherwise it completes at the close of that date's last 5m bar (normally 15:30). A date with no 5m bars never completes.

**Per bar, while a position is open** (including the bar it opens on), in this order:

1. **Force-close** (§8): the last bar of a date on or after the force-close day. Exit at the bar's close, stamped at its close time. Nothing else runs on that bar.
2. **Open check**, on the date's first bar only. Compare the session open (this bar's open) with the current stop. If it is strictly beyond the stop (LONG: `open < stop`, SHORT: `open > stop`), exit at that open, stamped at the bar's `ts`, with reason **`open_gap`**. Otherwise carry on to step 3 on the same bar: the first bar's close is tested too.
3. **Breach test**, only if this bar completes a check candle. Test that candle's close against the stop **before** any signal candle completing at the same time ratchets it. The test is strict: LONG `close < stop`, SHORT `close > stop`. A close equal to the stop is not a breach.
   - On the **date's last check candle**: no exit. The bot can't exit then, because the market is no longer live when that candle completes. The breach is counted in `breaches_discarded`, and the next session's open check (step 2) decides.
   - Otherwise exit at the check candle's close, stamped at its end, with reason `trailing_stop`.
4. **Ratchet**: apply every signal candle that has completed by this bar's close. This happens **after** the breach test, so a tighter stop applies from the next check candle. Ties follow the bot's event order: session open, then check candle, then ratchet. A signal candle that completed before this bar started is applied before step 1. This happens only after a hole in the 5m data. One that completed before the check candle's end is applied before step 3.

Example (`1h` signal, `5m` check): the 12:15 1h candle completes at 13:15 and moves a LONG stop from 98 to 100. The 13:10 bar closes at 99. That close is tested against 98, so there is no exit. The 13:15 bar closes at 99, and that is tested against 100: exit at 13:20.

With `stop_check_timeframe: 15m` and a `1h` signal, only the closes of the 09:15–09:30, 09:30–09:45, … candles are tested. A 5m close beyond the stop inside a 15m candle does not exit if the candle closes back inside.

### Exit rules (close-based)

The six close-based rules are tested on each **completed signal candle** (`timeframe`), on the cash underlying, starting with the entry candle itself (its own close is the first one tested). A rule that fires does not exit at once: the exit **fills at the open of the next 5m bar** after the candle completes, i.e. at the start of the next signal candle, or at the next session's first bar when the candle is the date's last. That bar's open is the underlying price handed to the instrument, which prices the exit as for any other exit. If there is no next bar the position stays open at the end of the data. Force-close (§8) on the same bar wins.

**Ratcheting.** Every close-based rule is a ratcheting stop (the TradingView "MR System" variants 2 to 7). Each tested candle gives a **level**; the stop is the best level since entry (the highest for a LONG, the lowest for a SHORT), so it only ever moves in the trade's favour and a worse level is ignored. The first level is set by the entry candle. The stop is updated with the candle's level **first**, then the candle's test price is compared with the updated stop (strict: a tie does not fire). A NaN level changes nothing.

| `exit_rule` | Level on candle `i` (LONG) | Test price | Fires when |
|---|---|---|---|
| `close_below_prev_open` | `open[i-1]` | `close[i]` | `close[i] < stop` |
| `open_below_prev_close` | `close[i-1]` | `open[i]` | `open[i] < stop` |
| `close_below_slow_sma` | `slow_ma[i]` | `close[i]` | `close[i] < stop` |
| `close_below_fast_sma` | `ma[i]` | `close[i]` | `close[i] < stop` |
| `ratchet_close` | `close[i]` | `close[i]` | `close[i] < stop` |
| `ratchet_low` | `low[i]` (SHORT: `high[i]`) | `close[i]` | `close[i] < stop` |

- `open_below_prev_close`: the rule is about the candle's own open, but the engine only acts when the candle completes, so the exit is **one candle later** than the gap itself. That matches the TradingView strategy, which cannot act on a bar's own open in a backtest.
- `close_below_slow_sma`: the slow MA is the `long_sma_filter_period` MA, computed even when `enable_long_sma_filter` is false. `close_below_fast_sma` uses the trigger MA.
- `ratchet_close`: the stop is the highest close since entry. `ratchet_low`: the stop is the highest low since entry; a candle that wicks below the stop but closes above it changes nothing.
- `final_trailing_stop` reports the stop at the exit for every close-based rule.

SHORT mirrors every comparison. NaN indicator values never fire.

These rules have **no hard stop**: no `open_gap`, no intraday or check-candle test. A sharp intrabar move is only acted on at the next candle completion. `atr_period`, `atr_multiplier` and `stop_check_timeframe` do not affect them (§10 collapses them), except that `futures_hedged` with `hedge_mode: stop` still derives its hedge strike from `atr_period × atr_multiplier`. `initial_stop` is `NA`. A `roll_on_force_close` roll skips the `beyond_stop` test and carries the close-based stop.

### Intraday data gaps — `max_data_gap_minutes`

- While a position is open, a same-date jump between consecutive 5m bars larger than `max_data_gap_minutes` is a **gap**. It adds 1 to `data_gap_count` and `(ts − previous ts) − 5` minutes to `total_gap_minutes` on the trade row, so affected trades can be filtered or discounted during review.
- A bar after a gap gets **no special test**. It goes through the breach test (step 3) like any other bar. Session boundaries (any change of date) are not gaps; the open check covers them.

---

## 5. Position Rules

- **Maximum one open position per instrument at a time.**
- While a position is open, further crossover signals — in either direction — are **ignored**. Positions terminate only via the trailing stop (§4), force-close (§8), or an exit-side data failure (§2).
- After an exit, re-entry follows `re_entry_mode` (§3).
- **No daily trade cap** and **no max-daily-loss / circuit breaker** in backtesting. Every valid signal that arrives while flat is taken.

---

## 6. Options Execution (Simulated)

The `spread_type` grid key (§10, options only, default `credit`) chooses what an options signal trades: a two-leg vertical spread (`credit` or `debit`), or a single bought option (`long_option`, see "Long option" at the end of this section).

### Contract selection

- **Expiry:** nearest expiry in `option_expiries` that is at least `days_to_expiry` **calendar days** out from the entry date.
- **ATM leg:** the strike nearest to spot among strikes actually present in `options` for that `(symbol, expiry, ts)` — the ATM strike is derived from available market data, not from a separate rounding rule.
- **OTM leg:** `hedge_strikes_away` strikes from the ATM leg, out of the money (lower for `PUT`, higher for `CALL`), counted in strikes actually present in the data for that expiry (e.g. `4` = 4 distinct strikes away, not 4 × a configured step).

### Leg construction

The `spread_type` grid key (§10, options only, default `credit`) chooses the spread. A debit spread is the credit spread reversed: the other option type, the ATM leg bought instead of sold.

| `spread_type` | Signal | Spread | Option type | ATM leg | OTM leg |
|---|---|---|---|---|---|
| `credit` | Long | Bull put spread | `PUT` (both legs) | sell | **Lower** strike, buy |
| `credit` | Short | Bear call spread | `CALL` (both legs) | sell | **Higher** strike, buy |
| `debit` | Long | Bull call spread | `CALL` (both legs) | buy | **Higher** strike, sell |
| `debit` | Short | Bear put spread | `PUT` (both legs) | buy | **Lower** strike, sell |

Everything else (expiry choice, ATM rule, `hedge_strikes_away`, fills, exits, force-close, costs) is the same in both modes.

### Quantity

```
quantity = lots × contract_multiplier
```

- `lots` — from position sizing (§7c): the fixed `lot_size` when dynamic sizing is off, sized from equity when it's on.
- `contract_multiplier` — units per lot, configured explicitly per instrument (NSE lot sizes have been revised several times over the data period; the value used should match the period being tested).
- Both legs trade the same quantity. Margin per lot is the spread's maximum loss: its width for a credit spread, the net debit paid for a debit spread (§7c).

### Fills

- Entry: **bought leg first, then sold leg.** Exit: **sold leg (bought back) first, then the bought leg.**
- Both legs fill unconditionally at their `close` price via the `data_lookahead` lookup — a price replay has no order book to reject a fill, so leg-failure and partial-fill logic do not apply.
- If either leg's price is unresolvable within `data_lookahead`, the whole signal is skipped rather than partially entered (§2).
- **Debit spreads:** if the net debit (`ATM price − OTM price`) is zero or negative at entry, the quotes are stale or crossed and the signal is skipped as `no_data_entry`.

### P&L

```
gross_pnl = (net_credit_at_entry - net_debit_at_exit) × quantity

net_credit_at_entry = sold_leg_price_entry - bought_leg_price_entry
net_debit_at_exit   = sold_leg_price_exit  - bought_leg_price_exit

net_pnl = gross_pnl - total_costs   (§9)
```

For a credit spread the sold leg is the ATM leg, so `net_credit_at_entry` is positive. For a debit spread it is the OTM leg, so `net_credit_at_entry` is negative (the debit paid); the formula is unchanged.

### Spread exit

Both legs are closed together at the same timestamp when the trailing stop triggers or force-close fires.

### Long option (`spread_type: long_option`)

One option is bought; nothing is sold against it.

| Signal | Option bought |
|---|---|
| Long | ATM `CALL` |
| Short | ATM `PUT` |

- **Contract:** the same expiry and ATM rule as the spreads ("Contract selection" above): the nearest expiry at least `days_to_expiry` calendar days out, and the listed strike nearest to spot at the entry anchor (tie → lower strike). There is no OTM leg, so `hedge_strikes_away` does not apply. A missing OTM strike can't skip the trade.
- **Fills:** entry buys the option at the anchor; exit sells it via the same per-leg lookup as a spread leg (§2). An unresolvable price is `no_data_entry` / `no_data_exit` as usual. A premium of zero or less at entry is a stale quote and is skipped as `no_data_entry`.
- **Quantity:** `lots × contract_multiplier`, as above. Margin per lot is the premium paid (§7c), which is the most the position can lose.
- **P&L:** the option is bought in both directions, so a SHORT signal gains when its put's price rises:

```
gross_pnl = (option_price_exit − option_price_entry) × quantity
net_pnl   = gross_pnl − total_costs   (§9)
```

- **Exit:** unchanged: the ATR trailing stop on spot (§4) or force-close before expiry (§8). There is no stop or target on the premium itself.

---

## 7. Futures Execution (Simulated)

- Contract: nearest expiry in `future_expiries` at least `days_to_expiry` **calendar days** out.
- Entry and exit fill at `futures.close` for the resolved timestamp (subject to `data_lookahead`).
- `quantity = lots × contract_multiplier`, with `lots` from position sizing (§7c), as for options.
- `gross_pnl = (exit_price - entry_price) × quantity` for longs; inverted for shorts.
- Same trailing-stop exit logic as options (§4).
- Signals and the stop come from the index (`cash`) or, with `signal_source: continuous_future`, from the continuous futures series (§3). Fills always use the traded contract's raw `close`.
- With `roll_on_force_close: true`, a force-closed position re-enters in the next contract (§8).

---

## 7b. Spot Execution (Simulated)

`instrument_type: spot` trades the underlying itself — there is no derivative leg and no contract chain. Both fill prices are values the engine has already frozen:

- **Entry fill = the entry-candle open** (`EntryIntent.entry_ref_price`, §3) — identical, by construction, to the price the initial stop is computed from.
- **Exit fill = the breaching check candle's close** (§4), or the session open for an `open_gap` exit, with spot-native prices. **No `data_lookahead` lookup occurs on the spot path** (no derivative row to resolve).

### Sizing

```
quantity = lots          (one lot = one share)
```

- `lots` comes from position sizing (§7c), the same as every other instrument type: a fixed `lot_size` shares when dynamic sizing is off, sized from equity when it's on. Margin per share is the entry price — 100%, delivery, no leverage.
- `SHORT` positions size **identically** on the entry price (no separate short formula).
- Spot blocks take no `contract_multiplier`.

### P&L and costs

- `gross_pnl = (exit_price - entry_price) × quantity` for longs; inverted for shorts — the futures formula (§7), reused verbatim.
- Charges use the **equity delivery** rate table (§9) on both orders, always.

### Short positions

Simulated shorts are fully symmetric with futures shorts — no overnight-short realism (borrow, SLB, or uptick rules) is modeled. This is an accepted abstraction, consistent with §13.

### No-expiry semantics

Spot positions carry **no contract expiry**: `force_close` (§8) never applies, and a position whose stop never breaches is reported as `open_at_end`. Direction gating (`enable_long_positions` / `enable_short_positions`, §10) behaves identically to derivatives.

---

## 7c. Position Sizing & Margin

Every instrument type sizes the same way. Each type defines how many units make one lot and how much margin one lot needs.

### Margin per lot

| Type | Units per lot | Margin per lot |
|---|---|---|
| Options credit spread | `contract_multiplier` | `abs(atm_strike − otm_strike) × contract_multiplier`: the spread's maximum loss, ignoring the credit received (slightly conservative) |
| Options debit spread | `contract_multiplier` | `(atm_price − otm_price) × contract_multiplier`: the net debit paid, which is the spread's maximum loss |
| Options long option | `contract_multiplier` | `option entry fill × contract_multiplier`: the premium paid, which is the maximum loss |
| Futures | `contract_multiplier` | `margin_pct × futures entry fill × contract_multiplier` |
| Spot | 1 | the entry fill: 100%, no leverage |
| Futures + option hedge (§7d) | `contract_multiplier` | `(margin_pct × futures entry fill + option entry fill) × contract_multiplier`: futures margin plus the premium paid. No hedge margin benefit is modelled (slightly conservative) |

Margin comes from the trade's own entry fill (the strikes and prices resolved at entry), so it follows the price level of the period being tested.

### Equity

```
equity_at_entry = starting_capital + Σ net_pnl of trades whose exit fill timestamp ≤ this entry's entry_ts
```

- One position at a time (§5) means the account is always flat at entry, so realised P&L is the whole account. No mark-to-market is needed.
- `NA` trades and skips add nothing (§2).
- **Look-ahead guard:** an exit price found by looking forward (`data_lookahead`, §2) can carry a timestamp later than the next entry. That trade's P&L is left out of that entry's equity and counts from the following entry on, so sizing never uses a price from the future.
- Each sweep cell (§10) keeps its own equity, starting from its instrument's `starting_capital`.

### Sizing

Set by the top-level `dynamic_position_sizing` (default `false`):

| | `false` (default) | `true` |
|---|---|---|
| Lots | `lot_size`, fixed | `floor(equity_at_entry × margin_utilization / margin_per_lot)`, capped at `max_lots` if set |
| Margin check | none | `lots < 1` → skip with reason `insufficient_margin` |
| Trade return (§12) | `net_pnl / starting_capital` | `net_pnl / equity_at_entry` |

- The entry fill is resolved first. A signal whose prices can't be resolved is `no_data_entry` (§2) and never reaches sizing.
- An `insufficient_margin` skip opens nothing. It appears in the trade log like any other skip, and the strategy is armed again immediately (§3). Margin depends on the entry price and strikes, so a later signal can still fill even though a flat account's equity doesn't change.
- `margin_required = lots × margin_per_lot` is recorded on every filled trade in **both** modes, so a fixed-lot run shows how much capital it actually needed.
- `margin_utilization` (0 < x ≤ 1) leaves a buffer: equity beyond the margin in use absorbs losses during a trade. It stands in for margin calls, which are not modeled (§13).

Example (futures, NIFTY at 26,000, `contract_multiplier: 65`, `margin_pct: 0.12`, `margin_utilization: 0.8`):

- Margin per lot = 0.12 × 26,000 × 65 = ₹2,02,800.
- Equity ₹5,00,000 → floor(4,00,000 / 2,02,800) = **1 lot**.
- Equity ₹1,90,000 → floor(1,52,000 / 2,02,800) = 0 → skipped as **`insufficient_margin`**.

---

## 7d. Futures + Option Hedge (Simulated)

`instrument_type: futures_hedged` trades the future and buys a protective option with it:

| Signal | Future | Option bought |
|---|---|---|
| Long | buy | `PUT` |
| Short | sell | `CALL` |

The stop, exits and force-close are those of every other type (§4, §8); the hedge changes only fills, margin, P&L, costs and marks.

### Contract selection

- **Expiry:** the futures expiry, chosen as in §7 (nearest in `future_expiries` at least `days_to_expiry` calendar days out). The option uses **the same expiry**; weekly option expiries are never used. If that expiry has no priced option chain within `data_lookahead` (it is missing from the `options` table), the signal is skipped `no_data_entry`.
- **Strikes:** the distinct strikes with a non-`NULL` close at the option anchor minute, as in §2 and §6.
- **Strike** — set by the grid key `hedge_mode` (§10). Every mode uses only spot-derived values (§1), never option prices:

| `hedge_mode` | Strike |
|---|---|
| `strikes` | ATM = the listed strike nearest the entry reference price (tie → lower, as §6). Hedge = `hedge_otm_strikes` listed strikes below ATM for a put, above for a call. Off the end of the chain → `no_data_entry` |
| `pct` | The listed strike nearest `entry_ref × (1 − hedge_otm_pct / 100)` for a put, `× (1 + hedge_otm_pct / 100)` for a call |
| `stop` | The listed strike nearest the trade's initial stop (§4: `entry_ref ∓ ATR × atr_multiplier`), so the option starts paying off around where the stop would exit |

For `pct` and `stop`, a tie between two strikes goes further out of the money (the lower strike for a put, the higher for a call).

### Fills

- Entry: **option first** (at the anchor minute), **then the future** (its own `data_lookahead` lookup). Exit: **future first, then option**, each with the full window. The exit fill timestamp is the later of the two matched minutes.
- Either leg unresolvable at entry skips the signal (`no_data_entry`); at exit the trade is `no_data_exit` (§2). There is no partial entry and no last-price fallback.
- `quantity = lots × contract_multiplier`, the same for both legs.

### P&L

```
gross_pnl = futures_pnl + (option_exit − option_entry) × quantity
futures_pnl = (exit − entry) × quantity for longs; inverted for shorts (§7)
```

Charges are those of each leg's own market (§9). Trade legs: `leg1_*` is the future, `leg2_*` the option (§12).

---

## 8. Force-Close Before Expiry

- Config: `force_close_before_days_remain_expiry`, in **calendar days**.
- When the contract's expiry is that many calendar days away, the position is force-closed **at market close** on that day, at the corresponding `close` price — independent of the trailing stop.
- Exit reason recorded as `force_close`.
- Without this, a position whose stop never triggers could be carried into expiry/settlement.
- **Force-close day:** start from `expiry − force_close_before_days_remain_expiry` and step back one day at a time while that date has no 5m data, but never before the entry date. A force-close day on a holiday therefore moves earlier.
- **End of data:** if the force-close day is after the last date in the data, the step-back lands on the final trading day, so an options/futures position still open at the end is force-closed on the final bar with reason `force_close`. Spot has no expiry: a spot position still open at the end gets no trade row and is counted in the summary's `open_at_end`.

### Roll after force-close — `roll_on_force_close` (futures and options)

`roll_on_force_close` is a grid key for `futures` and `options` (default `false`; not for `spot` or `futures_hedged`). It follows the live bot's FC-3. For options read "contract" as "expiry": the spread (or long option) is re-opened with the same structure in the next expiry, with strikes chosen from the underlying's close at the force-close bar as for any entry (§6).

- **`false`**: after a force-close the strategy is flat until a fresh signal (§3).
- **`true`**: straight after the force-close, a new position is opened in the **same direction** in the next contract, at the same moment: the force-close bar's close.
  - The contract is chosen as for any entry (§7): the nearest expiry at least `days_to_expiry` calendar days after the force-close date. That is always a later contract, because `force_close_before_days_remain_expiry` must be less than `days_to_expiry` (§10).
  - The fill is that contract's `close` at the force-close timestamp, subject to `data_lookahead`.
  - Lots are sized again from the equity after the force-close (§7c).
  - The trailing stop's state carries over unchanged: the stop, the highest high / lowest low since entry and the initial stop. There is no entry-signal check. Signal candles completing at the force-close bar still ratchet the rolled position.
  - The rolled position is a new trade row with `entry_kind = roll`. Its `entry_ts` is the force-close timestamp, its `entry_price` the underlying's close of that bar, and its `initial_stop` the carried stop.
  - It exits like any position: by the stop, by its own force-close (which can roll again) or at the end of data.
  - Re-entry rules (§3) apply only when the position finally exits, not at the roll.
- **The roll is skipped**, and the strategy is flat as with `false`, when any of these holds:
  - The position's direction is switched off (`enable_long_positions` / `enable_short_positions`).
  - The underlying's close at the force-close is beyond the carried stop. This is the live bot's beyond-stop check: a skipped trade row with reason `beyond_stop`.
  - The new contract's price can't be resolved: a skipped row with reason `no_data_entry`.
  - Dynamic sizing finds less than one lot: a skipped row with reason `insufficient_margin`.
- **Differences from the live bot:** the bot force-closes at 15:10 and the backtester at the last bar's close (about 15:30), so the roll fills at that later minute. The bot also re-checks the new legs' liquidity, which the backtester can't model.

---

## 9. Cost Model

Slippage is not modeled (only `close` prices are available), but **transaction costs are**, based on Zerodha's published charges, applied **per leg, per execution** (entry and exit are separate chargeable events):

| Charge | Options | Futures | Spot (Equity Delivery) |
|---|---|---|---|
| Brokerage | Flat ₹20 per executed order | min(0.03% of turnover, ₹20) per executed order | Flat ₹10 per executed order |
| STT | 0.15% of premium, **sell side only** | 0.05% of turnover, sell side only | 0.1% of turnover, **buy & sell (both sides)** |
| Transaction charges (NSE) | 0.03553% of premium | 0.00183% of turnover | 0.00307% of turnover |
| SEBI charges | ₹10 per crore of turnover | ₹10 per crore of turnover | ₹10 per crore of turnover |
| Stamp duty | 0.003% of premium, **buy side only** | 0.002% of turnover, buy side only | 0.015% of turnover, **buy side only** |
| GST | 18% on (brokerage + SEBI + transaction charges) | 18% on (brokerage + SEBI + transaction charges) | 18% on (brokerage + SEBI + transaction charges) |

- Positions are always squared off before expiry (§8), never exercised, so the higher "bought & exercised" STT rate does not apply. The same exclusion covers spot: spot positions are never exercised either.
- Spot exclusion notes: the **BSE** rates present in the source rate sheet (`docs/zerodha_charges.csv`) are unused — the engine trades NSE symbols. The **Equity Intraday** column is unused: spot trades are charged **delivery rates always** (§7b) — a same-day round trip still pays the delivery table, slightly overcharging real intraday behavior; accepted.
- Turnover / premium = `price × quantity` at that leg's fill, where `quantity = lots × units per lot` (§7c).
- A two-leg spread therefore incurs brokerage on 2 orders at entry and 2 at exit. A long option incurs 1 at entry (buy) and 1 at exit (sell).
- A `futures_hedged` trade (§7d) charges its futures orders at the futures rates and its option orders at the options rates.
- `cost_model_enabled` config flag can disable costs entirely for a pure signal-P&L comparison run. Defaults to **on**. With costs off, every charge is `0.0` (not `NA`) and `net_pnl = gross_pnl`.

### Rounding and order

Charges are computed **per order**, then each charge is summed across the trade's orders:

- STT is rounded half-up to the whole rupee (`floor(x + 0.5)`).
- Transaction, SEBI, stamp duty and futures brokerage use `round(x, 2)` on the float product.
- GST is `round(0.18 × (brokerage + SEBI + transaction), 2)`, using the already-rounded components.
- Options spread orders, in this order and whatever the direction: bought leg entry (buy), sold leg entry (sell), sold leg exit (buy back), bought leg exit (sell). Long option: entry (buy), exit (sell). Futures and spot: entry then exit, buy-then-sell for LONG, sell-then-buy for SHORT. Futures + option hedge: option entry (buy), futures entry, futures exit, option exit (sell).
- `total_costs = brokerage + STT + transaction + SEBI + stamp + GST`, summed in that order. `gross_pnl` is never rounded.

---

## 10. Parameter Sweep

Strategy parameters live in one `parameters` grid. Each key takes a single value or a list, and the engine runs **every combination** of the list values. There is no optimization or search, just full enumeration.

```yaml
parameters:
  timeframe: [1h, 4h]
  sma_period: [7, 14, 21]
  atr_period: 24
  atr_multiplier: [2.5, 3.0]
  days_to_expiry: 14
  hedge_strikes_away: 4
  spread_type: [credit, debit, long_option]
  hedge_mode: [strikes, pct, stop]
  hedge_otm_strikes: [2, 4]
  hedge_otm_pct: 1.5
  force_close_before_days_remain_expiry: 1
  signal_source: [index, continuous_future]
  roll_days_before_expiry: 8
  adjustment: add
  roll_on_force_close: [false, true]
  enable_long_sma_filter: [false, true]
  long_sma_filter_period: [50, 200]
  enable_short_positions: [true, false]
```

### Keys

| Key | Applies to | Required |
|---|---|---|
| `timeframe` | all | yes |
| `sma_period` | all | yes |
| `atr_period` | all | yes |
| `atr_multiplier` | all | yes |
| `stop_check_timeframe` | all | no, default `5m` (§4) |
| `exit_rule` | all | no, default `trailing_atr`: `trailing_atr`, `close_below_prev_open`, `open_below_prev_close`, `close_below_slow_sma`, `close_below_fast_sma`, `ratchet_close` or `ratchet_low` (§4) |
| `ma_type` | all | no, default `sma`: `sma` or `ema` (§3) |
| `entry_mode` | all | no, default `cross`: `cross` or `state` (§3) |
| `use_momentum_filter` | all | no, default `false` (§3) |
| `momentum_points` | all | no, default `3`: an integer from 2 to 10; used only when the filter is on (§3) |
| `momentum_method` | all | no, default `strict_closes`: `strict_closes`, `net_closes` or `highs_lows`; used only when the filter is on (§3) |
| `days_to_expiry` | options, futures, futures_hedged | when any of those instruments is configured |
| `force_close_before_days_remain_expiry` | options, futures, futures_hedged | when any of those instruments is configured |
| `hedge_strikes_away` | options, credit/debit spreads | when any options instrument is configured and `spread_type` includes `credit` or `debit` |
| `spread_type` | options | no, default `credit`: `credit`, `debit` or `long_option` (§6) |
| `hedge_mode` | futures_hedged | when any futures_hedged instrument is configured: `strikes`, `pct` or `stop` (§7d) |
| `hedge_otm_strikes` | futures_hedged, mode `strikes` only | when `hedge_mode` includes `strikes` |
| `hedge_otm_pct` | futures_hedged, mode `pct` only | when `hedge_mode` includes `pct` |
| `signal_source` | futures | no, default `index`: `index` or `continuous_future` (§3) |
| `roll_days_before_expiry` | futures, `continuous_future` only | no, default `8` calendar days (§3) |
| `adjustment` | futures, `continuous_future` only | no, default `add`: `add` or `ratio` (§3) |
| `roll_on_force_close` | futures, options | no, default `false` (§8). Every combination with `true` needs `force_close_before_days_remain_expiry` < `days_to_expiry` |
| `enable_long_sma_filter` | all | no, default `false` (§3) |
| `long_sma_filter_period` | all, only when the filter is on | no, default `50` (§3) |
| `enable_long_positions` | all | no, default `true` (§3) |
| `enable_short_positions` | all | no, default `true` (§3) |

### Expansion rules

- The grid expands **per instrument**, using only the keys that apply to it. Keys that don't apply are dropped and identical combinations collapse into one run, so `hedge_strikes_away: [2, 4]` doesn't run every futures or spot test twice.
- `long_sma_filter_period` is dropped where the filter is off: `enable_long_sma_filter: [false, true]` × `long_sma_filter_period: [50, 200]` gives 3 runs (off, on-50, on-200), not 4. It is kept when `exit_rule` is `close_below_slow_sma`, which needs it either way.
- `momentum_points` and `momentum_method` are dropped where `use_momentum_filter` is false: `use_momentum_filter: [false, true]` × `momentum_points: [3, 5]` gives 3 runs (off, on-3, on-5), not 4.
- Where `exit_rule` is not `trailing_atr`, no ATR stop runs, so `atr_period` and `atr_multiplier` collapse to their first listed value and `stop_check_timeframe` to `5m`: `exit_rule: [trailing_atr, ratchet_close]` × `atr_multiplier: [2, 3]` gives 3 runs, not 4. (`futures_hedged` with `hedge_mode: stop` keeps them, since the hedge strike uses them.)
- Each `hedge_mode` keeps only its own value key: `hedge_otm_strikes` only for `strikes`, `hedge_otm_pct` only for `pct`, neither for `stop`. `hedge_mode: [strikes, pct, stop]` × `hedge_otm_strikes: [2, 4]` × `hedge_otm_pct: [1, 2]` gives 2 + 2 + 1 = 5 hedge variants, not 12.
- `roll_days_before_expiry` and `adjustment` are dropped where `signal_source` is `index`: `signal_source: [index, continuous_future]` × `roll_days_before_expiry: [5, 8]` gives 3 runs, not 4.
- A combination with both `enable_long_positions` and `enable_short_positions` false could never trade, so it is dropped. `enable_long_positions: [true, false]` × `enable_short_positions: [true, false]` gives 3 runs (both, long only, short only). A grid where every combination has both directions off is rejected.
- List values must be non-empty and contain no duplicates.
- Every (instrument × combination) pair is one **sweep cell**, run independently with its own equity — no shared capital, no cross-instrument interaction.
- **Every cell produces its own full trade log.** No summary-only mode.
- `--dry-run` prints the total number of cells before anything runs. Grids multiply fast: 5 × 4 × 4 × 3 = 240 cells per instrument.

### `combo_id`

Deterministic. It lists **every applicable parameter, defaults included**, in a fixed order, so the id alone says what ran. Tokens, in order (a token appears only for the instrument types it applies to):

| Token | Parameter | Types |
|---|---|---|
| `tf4h` | `timeframe` | all |
| `sma7` | `sma_period` | all |
| `atr24` `mult3` | `atr_period`, `atr_multiplier` | all; left out when `exit_rule` is not `trailing_atr` (no ATR stop runs), unless `hedge_mode: stop` |
| `chk5m` | `stop_check_timeframe` (normalised: `60m` → `1h`) | all; left out with the ATR stop |
| `dte14` | `days_to_expiry` | options, futures, futures_hedged |
| `sigidx` or `cf8_add` / `cf8_ratio` | `signal_source` (`cf<roll_days_before_expiry>_<adjustment>` for `continuous_future`) | futures |
| `hedge4` | `hedge_strikes_away` | options (not `long_option`) |
| `credit` / `debit` / `longopt` | `spread_type` | options |
| `fhs4` / `fhp1.5` / `fhstop` | `hedge_mode` + `hedge_otm_strikes` / `hedge_otm_pct` | futures_hedged |
| `fcbd1` | `force_close_before_days_remain_expiry` | options, futures, futures_hedged |
| `rollfc` / `norollfc` | `roll_on_force_close` | futures, options |
| `lsma50` / `nolsma` | long-SMA filter on (with its period) / off | all |
| `xatr` `xcpo` `xopc` `xcss50` `xcfs` `xrcs` `xrls` | `exit_rule` (`xcss` carries the slow MA length) | all |
| `masma` / `maema` | `ma_type` | all |
| `entrycross` / `entrystate` | `entry_mode` | all |
| `mom3sc` / `mom5nc` / `mom3hl` | momentum filter on: `momentum_points` + `sc` (`strict_closes`), `nc` (`net_closes`) or `hl` (`highs_lows`). No token when the filter is off | all |
| `bothdir` / `longonly` / `shortonly` | `enable_long_positions`, `enable_short_positions` | all |

Examples:

- options: `tf4h_sma7_atr24_mult3_chk5m_dte14_hedge4_credit_fcbd1_nolsma_xatr_masma_entrycross_bothdir`. With `spread_type: long_option`, `hedge_strikes_away` does not apply, so `hedge…` is dropped: `…_dte14_longopt_fcbd1_…`. A list of `hedge_strikes_away` values therefore gives one `long_option` cell, not one per value.
- futures: `tf4h_sma7_atr24_mult3_chk5m_dte14_sigidx_fcbd1_norollfc_nolsma_xatr_masma_entrycross_bothdir`; continuous series: `…_dte14_cf8_ratio_fcbd1_rollfc_…`
- spot: `tf4h_sma7_atr24_mult3_chk5m_nolsma_xatr_masma_entrycross_bothdir`
- futures_hedged: `…_dte14_fhs4_fcbd1_…` (`hedge_mode: strikes`, 4), `…_fhp1.5_…` (`pct`), `…_fhstop_…` (`stop`)
- close-based exit, EMA, state entry, long only, no ATR stop: `tf4h_sma7_nolsma_xcpo_maema_entrystate_longonly`

Numbers use their shortest form (`3.0` → `3`, `2.5` → `2.5`). Two combinations that produce the same `combo_id` are rejected.

---

## 11. Run Configuration & Warm-up

Per-run (top-level) inputs — the full list is in the Configuration Summary:

- `start_date`, `end_date` — backtest window. No trades are generated before `start_date`.
- `instrument_list` — instruments included in this run.
- `data_lookahead` — minutes (§2).
- `max_data_gap_minutes` — gap threshold (§4).
- `cost_model_enabled` — §9.
- `re_entry_mode` — §3.
- `dynamic_position_sizing`, `margin_utilization` — §7c.
- `parameters` — the strategy grid, §10.

`starting_capital` is set **per instrument**: P&L accumulates against it for the equity curve, sizing (§7c) and return metrics. It is never shared across instruments.

### Warm-up

```
warmup_candles = max(sma_period, atr_period × 3, long_sma_filter_period if the filter is on)
```

Computed **per combination** (a sweep may include `atr_period: 50` or a 200-period filter, which a fixed candle count would break). The ×3 factor accounts for ta-lib's Wilder smoothing in ATR, which is recursive and converges gradually rather than being exact after `atr_period` bars — matching warm-up length is what keeps backtest ATR values consistent with a live implementation.

Warm-up candles are loaded from `cash` strictly **before** `start_date` (from the back-adjusted continuous series for `signal_source: continuous_future`, §3). If insufficient history exists, log a warning and delay the first eligible signal until enough candles have accumulated, rather than aborting the run.

Each sweep cell loads its own signal series, starting `warmup_candles` candles before `start_date` (or at the first available candle). Wilder ATR depends on where its series starts, so this keeps a cell's results independent of the other cells in the grid. A crossover is eligible when its candle starts on or after `start_date` and at least `warmup_candles` candles precede it in the series.

---

## 12. Metrics & Output (CSV)

### Metrics basis

- **Equity curve:** per-trade granularity, starting from `starting_capital`, accumulating net P&L.
- **Trade return:** `net_pnl / starting_capital` with dynamic sizing off, `net_pnl / equity_at_entry` with it on (§7c).
- **Sharpe / Sortino:** computed **per trade** — `mean(trade_returns) / stdev(trade_returns)` (Sortino using downside deviation). **Risk-free rate = 0, no annualization.**
- **Max drawdown:** `max_drawdown` and the drawdown-episode columns use the **closed-trade** equity curve. `max_drawdown_mtm` / `max_drawdown_mtm_pct` add an intra-trade **mark-to-market** curve (below).
- `NA` trades (unresolvable prices, §2) and `insufficient_margin` skips (§7c) are excluded from metrics and reported separately as counts.

#### Mark-to-market drawdown

The open position is valued at the close of every 5m bar it stays open through. This covers the entry bar and excludes the bar it exits on. These marks are for reporting only: no signal, stop, exit, fill or sizing reads them.

- **Mark** = realised equity (starting capital + net P&L of earlier filled trades) + the position's **unrealised gross P&L**. Costs are left out until the exit, when the trade's net P&L is booked.
- **Prices:**
  - Spot uses the bar's close.
  - Options and futures legs use the last non-NULL minute close of the held contract with `ts` ≤ the bar's close time. Derivative minute rows are stamped at their close: 09:16 is the first minute.
  - A missing minute carries the last price forward. Before a leg's first row, its entry price is used.
  - Unrealised P&L uses the trade's own P&L formula (§6, §7, §7b) with these prices in place of exit prices.
- **MTM curve:** seeded with `starting_capital`. Each filled trade adds its marks, then its exit point at `exit_ts`, which is realised equity after its net P&L. The exit points are the closed-trade curve, so `max_drawdown_mtm ≥ max_drawdown`.
- **Trades without P&L** (`no_data_exit`, and a spot position still open at the end) contribute no marks, just as they contribute nothing to the closed-trade curve.
- `max_drawdown_mtm` is the largest peak-to-trough fall in currency on this curve. `max_drawdown_mtm_pct` is the largest fall as a percentage of its running peak; it may come from a different episode than the currency maximum.
- `worst_open_pnl` (trades.csv) is the trade's lowest unrealised gross P&L across its marks. It is `NA` when the trade has no marks, for example when it exits on its entry bar. It can be positive if the trade never went below its entry. The summary's `worst_open_pnl` is the lowest across filled trades.

### Output structure

```
output/<run_id>/
  run_config.csv                          ← combo_id → full parameter set, plus run-level config
  summary.csv                             ← one row per (instrument × combo), all metrics
  <symbol>_<instrument_type>/<cell>_<combo_id>/trades.csv
  <symbol>_<instrument_type>/<cell>_<combo_id>/equity.csv
```

- `cell` — the cell's 1-based number in the run, zero-padded to at least 3 digits (`001_tf4h_sma7_atr24_mult3_dte14_hedge4_fcbd1/`). Cells are numbered instrument by instrument in grid order, which is also the row order of `summary.csv` and `run_config.csv`; both files carry the number in their first column, `cell`, so a summary row leads straight to its folder.

- `run_id` — run timestamp.
- Instrument folders include the type (e.g. `NIFTY_options/`), so options, futures and spot on the same symbol can run in one config. Two instrument blocks with the same `symbol` and `instrument_type` are rejected.
- `combo_id` — deterministic, built from the cell's applicable parameters (§10), e.g. `tf4h_sma14_atr24_mult3_chk5m_dte20_hedge4_credit_fcbd1_nolsma_xatr_masma_entrycross_bothdir`.

### `trades.csv`

One row per signal (filled or skipped):

- `combo_id`, `instrument`, `instrument_type`, `direction`, `entry_ts`, `exit_ts`
- underlying `entry_price` (spot), `initial_stop`, `final_trailing_stop`
- per-leg detail for up to two legs. `leg1_*` is the ATM leg of a spread (sold for credit, bought for debit), the bought option of a long option, the future of a `futures_hedged` trade, or the only leg of a futures or spot trade; `leg2_*` is the OTM leg of a spread or the bought option of a `futures_hedged` trade (`NA` otherwise). Each leg has `side` (buy/sell), `option_type`, `strike`, `expiry`, entry price and exit price (`NA` where a field doesn't apply, e.g. `strike` for futures)
- `lots`, `quantity` (`lots × units per lot`), `margin_required`, `equity_at_entry` (§7c)
- `gross_pnl`, cost breakdown (brokerage, STT, transaction, SEBI, stamp duty, GST), `total_costs`, `net_pnl`
- `worst_open_pnl` — lowest unrealised gross P&L while open (see "Mark-to-market drawdown")
- `exit_reason` — `trailing_stop` (a check-candle close beyond the stop), `open_gap` (a session open beyond the stop) or `force_close` for a closed trade; `no_data_entry`, `no_data_exit` or `insufficient_margin` for a skip (§2, §7c); `beyond_stop` for a roll skipped because the price was beyond the carried stop (§8)
- `entry_kind` — `signal` for a position opened by a signal, `roll` for one opened by `roll_on_force_close` (§8)
- A spot position still open at the end of data gets no row (§8); it is counted in the summary's `open_at_end`.

Rendering: `NA` for a missing value, `true`/`false` for booleans, ISO timestamps (`2021-03-04T09:15:00`), and Python `repr` for floats. Rows are in entry order.
- `data_gap_count`, `total_gap_minutes`
- `breaches_discarded` — check-candle closes beyond the stop that were not acted on because they fell on a date's last check candle (§4)
- `NA` in price/P&L fields where a leg could not be resolved or the signal was skipped

### `equity.csv`

Cumulative capital after each closed trade, for that combo/instrument.

### `summary.csv`

One row per (instrument × combo), starting with its `cell` number: total trades (trade rows), filled trades, `NA` trades (`no_data_entry` + `no_data_exit`), `insufficient_margin` skips, `open_at_end`, long/short signals ignored because the direction is disabled, highest `margin_required` (the most capital any one trade needed), win rate, total net P&L, total costs, max drawdown, `max_drawdown_mtm`, `max_drawdown_mtm_pct`, `worst_open_pnl`, `breaches_discarded` (summed over the cell's trades), Sharpe, Sortino, average trade P&L, average holding period, followed by the drawdown-episode columns: the top-8 drawdown percentages `drawdown_1_pct` through `drawdown_8_pct` (deepest first, `0.0`-padded when fewer than eight episodes), the average drawdown percentage `average_drawdown_pct`, and the maximum and average drawdown duration in hours `max_drawdown_duration_hours` / `avg_drawdown_duration_hours`.

#### Drawdown episode semantics

The eleven drawdown-episode columns segment the same **closed-trade** equity curve as the absolute max drawdown (see Metrics basis above):

- An episode runs from an equity peak until equity recovers to at least that peak. Exact equality closes the episode, and a later dip from the same (never re-advanced) peak opens a fresh episode; peaks advance only on a strict new high.
- Each episode's depth percentage divides by that episode's own peak — `(peak - trough) / peak × 100` — not by `starting_capital` and not by the absolute-maximum episode's peak. The top-8 list ranks episodes by this percentage, deepest first, padded with `0.0` when fewer than eight episodes exist.
- The terminal unrecovered episode (the curve ends below its running peak) participates fully: its depth counts in the top-8 and in the average. Its duration — peak to the last observed equity point — is a lower bound (at least this long), not an exact recovery time.
- When the peak is the seed row (no trade exit observed at the peak yet), duration is measured from the first trade-exit timestamp.
- Cells with zero episodes render `0.0` in all eleven columns, never `NA` — "no drawdown observed" is a fact, not a missing value.
- The average drawdown percentage covers all episodes; every well-formed episode has depth greater than zero by construction (an episode only opens when equity dips below its peak), so the average excludes nothing.
- Durations are calendar hours, on the same basis as average holding period.

---

## 13. Out of Scope

- Optimization or search algorithms over parameters — the grid (§10) is plain full enumeration.
- Per-instrument parameter grids — one grid applies to every instrument.
- Portfolio-level / shared-capital backtesting across instruments.
- Margin calls and mark-to-market margin checks during a trade, and exchange SPAN margin files — margin is the §7c approximation, checked at entry only. Intra-trade marks (§12) are reported, but never trigger an exit or a margin call.
- Slippage modeling — `close`-price fills only.
- Partial fills, leg-failure simulation, order retries — not meaningful in a price replay.
- Live execution, broker/data-provider integration, Telegram notifications, crash recovery / state persistence.
- Daily trade caps and max-daily-loss / circuit breakers.
- `vix_close`, `oi`, `implied_future`.

---

## Configuration Summary

### Top-level

| Key | Example | Required | Purpose |
|---|---|---|---|
| `database_path` | `/…/market_data.duckdb` | yes | DuckDB file, opened read-only |
| `start_date` / `end_date` | `2021-01-01` | yes | Backtest window (2020 onward with options/futures; spot-only runs may start from 2015 — §2) |
| `data_lookahead` | `0`, `1`, `5` | yes | Minutes to look ahead for a derivative price before skipping (§2); unused for spot fills |
| `max_data_gap_minutes` | `15` | yes | Threshold for treating missing 5m bars as a gap (§4) |
| `cost_model_enabled` | `true` | yes | Toggle transaction cost simulation (§9) |
| `re_entry_mode` | `strict_reset` | no, default `strict_reset` | Re-entry rule after an exit: `strict_reset` or `immediate` (§3) |
| `dynamic_position_sizing` | `false` | no, default `false` | Size lots from equity, with a margin check (§7c) |
| `margin_utilization` | `0.8` | when dynamic sizing is on | Share of equity usable as margin, 0 < x ≤ 1 (§7c); ignored when sizing is off |
| `workers` | `4` | no, default `1` | Parallel sweep workers |
| `instrument_list` | — | yes | Instruments included in this run |
| `parameters` | — | yes | Strategy parameter grid (§10) |

### Per instrument

| Key | Example | Applies to | Required | Purpose |
|---|---|---|---|---|
| `symbol` | `NIFTY` | all | yes | Matches `symbol` in the database |
| `instrument_type` | `options` | all | yes | `options` / `futures` / `futures_hedged` / `spot`: the execution vehicle |
| `starting_capital` | `300000` | all | yes | Capital base for equity, sizing and returns |
| `lot_size` | `1` | all | yes | Lots per trade when dynamic sizing is off (shares, for spot) |
| `contract_multiplier` | `65` | options, futures, futures_hedged | yes | Units per lot |
| `margin_pct` | `0.12` | futures, futures_hedged | yes | Margin as a share of contract value (§7c) |
| `max_lots` | `10` | all | no, no cap | Lot cap when dynamic sizing is on |

Strategy parameters (`timeframe`, the SMA/ATR settings, the expiry settings, `spread_type`, the SMA filter and the direction switches) are **not** instrument keys. They live in the `parameters` grid (§10).

### Validation

- Unknown keys are rejected everywhere.
- An instrument key that doesn't apply to the block's type (e.g. `contract_multiplier` on a spot block) is rejected.
- Grid keys that no configured instrument uses are ignored (§10), so switching instrument types doesn't force config edits.
- Config validation (pydantic) reports every problem at once, never just the first, and the run exits with code 2.

### Example

```yaml
database_path: /Volumes/micron1TB/options_data/duckDB/market_data.duckdb
start_date: 2021-01-01
end_date: 2025-12-31
data_lookahead: 1
max_data_gap_minutes: 15
cost_model_enabled: true
dynamic_position_sizing: true
margin_utilization: 0.8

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
    max_lots: 10

parameters:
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

This runs 2 timeframes × 2 SMA periods × 2 filter settings = 8 cells per instrument, 16 in total.

---

## Changes from the original engine

v1 matches the original engine (`backtesting-sma`) except for:

1. **Position sizing and margin (§7c)** — new. With `dynamic_position_sizing: false` (the default), options and futures size exactly as before (`lot_size × contract_multiplier`).
2. **Spot sizing (§7b)** — the old all-in rule `floor(starting_capital / entry_price)` and its `insufficient_capital` skip are gone. Spot trades a fixed `lot_size` shares with sizing off, or sizes from equity (§7c) with it on.
3. **SMA trend filter (§3)** — new, off by default.
4. **Parameter grid (§10)** — replaces the explicit `parameter_combinations` list. `timeframe`, every strategy key and the direction switches (`enable_long_positions` / `enable_short_positions`) moved out of the instrument block into the grid.
5. **Output (§12)** — instrument folders include the type (`NIFTY_options/`); `combo_id` includes the timeframe; trade legs use `leg1_*` / `leg2_*` columns; new `lots`, `margin_required` and `equity_at_entry` columns and new summary columns.
6. **Config validation** — pydantic replaces the hand-written validator; still reports every problem at once, exit code 2.
7. **Re-entry timing fix (§3)** — the original only looked for a new signal when a signal candle completed. In `immediate` mode, after an exit on a day's last bar, a cross on that day's final candle was noticed hours into the next day but stamped with that day's 09:15 entry, skipping the 5m checks in between and leaving the entry candle out of the trailing stop. v1 picks the next signal straight after every exit, so the entry opens on its real entry bar. `strict_reset` can't trigger this and is unaffected.
8. **Warm-up per cell (§11)** — the original started every combo's signal series at the largest warm-up of all combos on that timeframe, so a combo's ATR depended on the rest of the grid. v1 starts each cell's series at its own warm-up.
9. **`no_data_exit` label (§12)** — the original wrote `trailing_stop`/`force_close` in `exit_reason` on exit-side skips; v1 writes `no_data_exit`. `combo_id` numbers use the shortest form (`3`, `2.5`) rather than 6 significant digits.
10. **Mark-to-market drawdown (§12)** — new `max_drawdown_mtm`, `max_drawdown_mtm_pct` and `worst_open_pnl` columns. The original reported closed-trade drawdown only; that column is unchanged.
11. **Stop timing matches the live bot (§4)** — new `stop_check_timeframe` grid key, default `5m`. Even at `5m`, exits change in four ways:
    - The breach test runs **before** a signal candle completing at the same time ratchets the stop. The original ratcheted first.
    - The first bar of a date tests its open **and** its close. The original tested only the open.
    - A bar after an intraday gap tests its close only. The original tested only its open.
    - A breach on a date's last check candle is discarded and counted in `breaches_discarded`. The original exited at 15:30.

    An exit at a session open is labelled `open_gap` instead of `trailing_stop`.
12. **Entry signal ties (§3)** — a close exactly on the trigger line counts as "not above" / "not below" (the bot's `sma_cross`). The original carried the previous candle's side through a tie.
13. **Re-entry at the exit boundary (§3)** — a cross whose signal candle ends exactly when a check candle's breach exits can enter at that moment. The original required the entry candle to start strictly after the exit. Affects `immediate`; `strict_reset` arming is unchanged.
14. **Debit spreads (§6, §7c, §10)** — new `spread_type` grid key, options only. `credit` (the default) is the original bull put / bear call spread, unchanged. `debit` trades a bull call spread on LONG and a bear put spread on SHORT, with margin equal to the net debit paid. With `credit`, output is byte-identical to the engine before this change.
15. **Futures + option hedge (§7d)** — new `futures_hedged` instrument type and grid keys `hedge_mode`, `hedge_otm_strikes` and `hedge_otm_pct`. `run_config.csv` gains those three columns (`NA` for the other types); every other type's trades, `combo_id`s and costs are unchanged.
16. **Long option (§6, §7c, §10)** — new `spread_type` value `long_option`: a LONG buys the ATM call, a SHORT buys the ATM put, with margin equal to the premium paid. `hedge_strikes_away` is not used by these cells and is no longer required when `long_option` is the only `spread_type`. `run_config.csv` gains a `spread_type` column (`NA` for non-options types); trades, `combo_id`s and costs of every other cell are unchanged.
17. **Continuous futures signals and roll after force-close (§3, §8, §10, §12)** — new futures-only grid keys. `signal_source: continuous_future` takes signals, the ATR stop and the stop checks from a continuous series stitched from the futures contracts (calendar roll `roll_days_before_expiry` before expiry, `add` or `ratio` adjustment, built in memory from 1-minute closes). `roll_on_force_close: true` re-enters the same direction in the next contract after a force-close, carrying the stop over. `trades.csv` gains an `entry_kind` column and `run_config.csv` gains the four keys (`NA` for other types). With the defaults (`index`, `false`), trades, `combo_id`s and costs of every cell are unchanged.
18. **Exit rules, MA type, entry mode (§3, §4, §10)** — new grid keys `exit_rule`, `ma_type` and `entry_mode`, all for every instrument type, with defaults (`trailing_atr`, `sma`, `cross`) that reproduce the previous behaviour: trades, `combo_id`s and costs of existing configs are unchanged. `exit_rule` adds five close-based exits (from the TradingView "MR System" strategy). `ma_type: ema` switches both moving averages to EMAs. `entry_mode: state` enters whenever flat and the close is beyond the line, instead of waiting for a cross. `run_config.csv` gains `exit_rule`, `ma_type` and `entry_mode` columns.
19. **Ratcheting close-based exits, `ratchet_low`, momentum filter (§3, §4, §10)** — all from the TradingView "MR System" strategy. (a) `exit_rule: ratchet_low` is new. (b) **Behaviour change:** `close_below_prev_open`, `open_below_prev_close`, `close_below_slow_sma` and `close_below_fast_sma` are now ratcheting stops, like the TradingView variants 2 to 5: the stop is the best level since entry instead of the latest candle's own level, so these four exit as early or earlier than before and their results differ from earlier runs (same `combo_id`s). `final_trailing_stop` is now reported for all close-based rules. (c) New grid keys `use_momentum_filter`, `momentum_points`, `momentum_method`; with the default (off) trades are unchanged and `combo_id`s are unchanged (the `mom…` token appears only when the filter is on). `run_config.csv` gains the three columns.

**Checking v1 against the original:** up to commit `df42513` (changes 1–10), with sizing off, the filter off, `strict_reset` and the same parameters, options and futures trade logs matched the original trade for trade: same entries, exits, prices, P&L and costs. The original was run with one combo per config (change 8), and spot was excluded because its sizing changed. Changes 11–13 alter exits and entries by design, so `tests/test_oracle.py` is now skipped. Each difference between `df42513` and the current engine on the real data was traced to one of changes 11–13 (see `docs/TESTING.md`).
