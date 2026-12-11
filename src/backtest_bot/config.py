"""Config loading: strict YAML, pydantic validation, parameter-grid expansion.

Spec: §10 (grid), §11 (run config), Configuration Summary.
Every problem is collected and reported at once; the CLI exits 2 on ConfigError.
"""

from __future__ import annotations

import itertools
import math
import re
from dataclasses import dataclass, replace
from datetime import date
from pathlib import Path
from typing import Annotated, Literal, Union

import yaml
from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    ValidationError,
    field_validator,
    model_validator,
)

TIMEFRAMES = ("1h", "2h", "4h", "1d")
BASE_BAR_MINUTES = 5           # the 5m cash bars every price check runs on
SESSION_MINUTES = 375          # NSE regular session, 09:15–15:30 (one 1d candle)
DEFAULT_STOP_CHECK = "5m"
EXIT_RULES = ("trailing_atr", "close_below_prev_open", "open_below_prev_close",
              "close_below_slow_sma", "close_below_fast_sma", "ratchet_close")
DEFAULT_EXIT_RULE = "trailing_atr"
# combo_id tag per exit rule
EXIT_RULE_TAGS = {"trailing_atr": "xatr", "close_below_prev_open": "xcpo", "open_below_prev_close": "xopc",
                  "close_below_slow_sma": "xcss", "close_below_fast_sma": "xcfs",
                  "ratchet_close": "xrcs", "ratchet_low": "xrls"}
MOMENTUM_TAGS = {"strict_closes": "sc", "net_closes": "nc", "highs_lows": "hl"}
DEFAULT_ROLL_DAYS = 8          # continuous futures: calendar days before expiry (bot DATA-10)
_CHECK_TF = re.compile(r"([1-9][0-9]*)(m|h)")


def timeframe_minutes(tf: str) -> int:
    """`1h` → 60, `15m` → 15, `1d` → one session (375). Raises ValueError otherwise."""
    if tf == "1d":
        return SESSION_MINUTES
    m = _CHECK_TF.fullmatch(tf) if isinstance(tf, str) else None
    if not m:
        raise ValueError(f"invalid timeframe {tf!r}: use <N>m or <N>h, e.g. 5m, 15m, 1h")
    n = int(m.group(1))
    return n * 60 if m.group(2) == "h" else n


def canonical_timeframe(tf: str) -> str:
    """Shortest spelling: `60m` → `1h`, `90m` stays `90m`."""
    minutes = timeframe_minutes(tf)
    return f"{minutes // 60}h" if minutes % 60 == 0 else f"{minutes}m"


def check_timeframe_problem(signal_tf: str, check_tf: str) -> str | None:
    """Why `check_tf` can't check stops for `signal_tf`, or None (spec §4).

    The check interval must be a whole number of base bars, and every signal-candle
    boundary must be a check-candle boundary: the signal interval is a whole multiple
    of the check interval. A 1d candle spans the whole session (09:15–15:30), whose
    ends are always check boundaries, so any check interval up to a session fits it.
    """
    c = timeframe_minutes(check_tf)
    if c % BASE_BAR_MINUTES:
        return (f"stop_check_timeframe {check_tf} is not a whole multiple of the "
                f"{BASE_BAR_MINUTES}m base bars (1m needs 1-minute bars, which this "
                "engine doesn't load)")
    s = timeframe_minutes(signal_tf)
    if c > s:
        return f"stop_check_timeframe {check_tf} is longer than timeframe {signal_tf}"
    if signal_tf != "1d" and s % c:
        return (f"timeframe {signal_tf} is not a whole multiple of "
                f"stop_check_timeframe {check_tf}")
    return None


InstrumentType = Literal["options", "futures", "spot", "futures_hedged"]
DERIVATIVE_TYPES = frozenset({"options", "futures", "futures_hedged"})


class ConfigError(Exception):
    """A user-facing configuration problem (exit code 2). Holds every problem found."""

    def __init__(self, problems: list[str] | str, source: str | None = None):
        self.problems = [problems] if isinstance(problems, str) else list(problems)
        self.source = source
        super().__init__(self.render())

    def render(self) -> str:
        where = f" in {self.source}" if self.source else ""
        lines = [f"Config validation failed — {len(self.problems)} problem(s){where}:"]
        lines += [f"  {i}. {p}" for i, p in enumerate(self.problems, 1)]
        return "\n".join(lines)


# ---------------------------------------------------------------------------
# Strict YAML (duplicate keys rejected; empty / non-mapping root rejected)
# ---------------------------------------------------------------------------

class _StrictLoader(yaml.SafeLoader):
    pass


def _no_duplicate_keys(loader, node, deep=False):
    mapping = {}
    for k_node, v_node in node.value:
        key = loader.construct_object(k_node, deep=deep)
        try:
            duplicate = key in mapping
        except TypeError:
            raise ConfigError(f"unhashable mapping key {key!r}") from None
        if duplicate:
            raise ConfigError(f"duplicate key {key!r}")
        mapping[key] = loader.construct_object(v_node, deep=deep)
    return mapping


_StrictLoader.add_constructor(
    yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, _no_duplicate_keys)


def load_yaml(path: str | Path) -> dict:
    path = Path(path)
    try:
        text = path.read_text(encoding="utf-8")
    except UnicodeDecodeError as e:
        raise ConfigError(f"not valid UTF-8 text ({e})", str(path)) from e
    except OSError as e:
        raise ConfigError(f"cannot read config file: {e.strerror or e}", str(path)) from e
    try:
        data = yaml.load(text, Loader=_StrictLoader)
    except ConfigError as e:
        raise ConfigError(e.problems, str(path)) from None
    except yaml.YAMLError as e:
        raise ConfigError(f"malformed YAML: {e}", str(path)) from e
    if data is None:
        raise ConfigError("config file is empty", str(path))
    if not isinstance(data, dict):
        raise ConfigError(
            f"config root must be a mapping, got {type(data).__name__}", str(path))
    return data


# ---------------------------------------------------------------------------
# Pydantic models
# ---------------------------------------------------------------------------

_STRICT = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False, frozen=True)

PosInt = Annotated[int, Field(gt=0)]
NonNegInt = Annotated[int, Field(ge=0)]
PosFloat = Annotated[float, Field(gt=0)]
Fraction = Annotated[float, Field(gt=0, le=1)]


def _check_tf_ok(v: str) -> str:
    timeframe_minutes(v)  # raises ValueError with the message
    if v == "1d":
        raise ValueError("stop_check_timeframe must be in minutes or hours, e.g. 5m, 15m, 1h")
    return v


CheckTimeframe = Annotated[str, AfterValidator(_check_tf_ok)]


def _signal_tf_ok(v: str) -> str:
    """Any whole multiple of the 5m base bars (`15m`, `1h`, `90m`) or `1d`; `60m` → `1h`."""
    minutes = timeframe_minutes(v)  # raises ValueError with the message
    if v != "1d" and minutes % BASE_BAR_MINUTES:
        raise ValueError(f"timeframe {v!r} is not a whole multiple of the "
                         f"{BASE_BAR_MINUTES}m base bars")
    return v if v == "1d" else canonical_timeframe(v)


Timeframe = Annotated[str, AfterValidator(_signal_tf_ok)]


class _InstrumentBase(BaseModel):
    model_config = _STRICT

    symbol: str
    starting_capital: PosFloat
    lot_size: PosInt
    max_lots: PosInt | None = None

    @field_validator("symbol")
    @classmethod
    def _symbol_ok(cls, v: str) -> str:
        if not v or v != v.strip():
            raise ValueError("must be non-empty with no surrounding whitespace")
        if "/" in v or v in (".", ".."):
            raise ValueError("must not contain '/' or be '.'/'..'")
        return v

    @property
    def folder(self) -> str:
        return f"{self.symbol}_{self.instrument_type}"


class OptionsInstrument(_InstrumentBase):
    instrument_type: Literal["options"]
    contract_multiplier: PosInt


class FuturesInstrument(_InstrumentBase):
    instrument_type: Literal["futures"]
    contract_multiplier: PosInt
    margin_pct: Fraction


class SpotInstrument(_InstrumentBase):
    instrument_type: Literal["spot"]


class FuturesHedgedInstrument(_InstrumentBase):
    """A future plus a bought protective option (spec §7d)."""

    instrument_type: Literal["futures_hedged"]
    contract_multiplier: PosInt
    margin_pct: Fraction


Instrument = Annotated[
    Union[OptionsInstrument, FuturesInstrument, SpotInstrument, FuturesHedgedInstrument],
    Field(discriminator="instrument_type"),
]


def _grid(t):
    """A grid key: one value or a non-empty list of values."""
    return t | list[t]


class Parameters(BaseModel):
    """The §10 strategy grid as written in the config (scalars or lists)."""

    model_config = _STRICT

    timeframe: _grid(Timeframe)
    sma_period: _grid(PosInt)
    atr_period: _grid(PosInt)
    atr_multiplier: _grid(PosFloat)
    stop_check_timeframe: _grid(CheckTimeframe) = DEFAULT_STOP_CHECK
    days_to_expiry: _grid(NonNegInt) | None = None
    force_close_before_days_remain_expiry: _grid(NonNegInt) | None = None
    hedge_strikes_away: _grid(PosInt) | None = None
    spread_type: _grid(Literal["credit", "debit", "long_option"]) = "credit"
    hedge_mode: _grid(Literal["strikes", "pct", "stop"]) | None = None
    hedge_otm_strikes: _grid(PosInt) | None = None
    hedge_otm_pct: _grid(PosFloat) | None = None
    signal_source: _grid(Literal["index", "continuous_future"]) = "index"
    roll_days_before_expiry: _grid(PosInt) = DEFAULT_ROLL_DAYS
    adjustment: _grid(Literal["add", "ratio"]) = "add"
    roll_on_force_close: _grid(bool) = False
    enable_long_sma_filter: _grid(bool) = False
    long_sma_filter_period: _grid(PosInt) = 50
    enable_long_positions: _grid(bool) = True
    enable_short_positions: _grid(bool) = True
    exit_rule: _grid(Literal["trailing_atr", "close_below_prev_open",
                             "open_below_prev_close", "close_below_slow_sma",
                             "close_below_fast_sma", "ratchet_close",
                             "ratchet_low"]) = DEFAULT_EXIT_RULE
    ma_type: _grid(Literal["sma", "ema"]) = "sma"
    entry_mode: _grid(Literal["cross", "state"]) = "cross"
    use_momentum_filter: _grid(bool) = False
    momentum_points: _grid(Annotated[int, Field(ge=2, le=10)]) = 3
    momentum_method: _grid(Literal["strict_closes", "net_closes", "highs_lows"]) = "strict_closes"

    @field_validator("*", mode="after")
    @classmethod
    def _list_rules(cls, v):
        if isinstance(v, list):
            if not v:
                raise ValueError("list must be non-empty")
            seen = []
            for x in v:
                # 3 and 3.0 are duplicates; True and 1 never mix (bools are strict).
                if any(x == y and isinstance(x, bool) == isinstance(y, bool)
                       for y in seen):
                    raise ValueError(f"duplicate value {x!r}")
                seen.append(x)
        return v

    def values(self, key: str) -> list:
        v = getattr(self, key)
        return list(v) if isinstance(v, list) else [v]


class RunConfig(BaseModel):
    model_config = _STRICT

    database_path: str
    start_date: date
    end_date: date
    data_lookahead: NonNegInt
    max_data_gap_minutes: NonNegInt
    cost_model_enabled: bool
    re_entry_mode: Literal["strict_reset", "immediate"] = "strict_reset"
    dynamic_position_sizing: bool = False
    margin_utilization: Fraction | None = None
    workers: PosInt = 1
    instrument_list: Annotated[list[Instrument], Field(min_length=1)]
    parameters: Parameters

    @field_validator("start_date", "end_date", mode="before")
    @classmethod
    def _plain_date(cls, v):
        # YAML gives datetime for "2021-01-01 09:15"; only plain dates are valid.
        if not (isinstance(v, date) and type(v) is date):
            raise ValueError("must be a plain date like 2021-01-01")
        return v

    @model_validator(mode="after")
    def _cross_field(self):
        problems = []
        if self.start_date >= self.end_date:
            problems.append("start_date must be before end_date")
        if self.dynamic_position_sizing and self.margin_utilization is None:
            problems.append(
                "margin_utilization is required when dynamic_position_sizing is true")
        types = {i.instrument_type for i in self.instrument_list}
        p = self.parameters
        if types & DERIVATIVE_TYPES:
            for key in ("days_to_expiry", "force_close_before_days_remain_expiry"):
                if getattr(p, key) is None:
                    problems.append(
                        f"parameters.{key} is required when an options, futures or "
                        "futures_hedged instrument is configured")
        for tf in p.values("timeframe"):
            for chk in p.values("stop_check_timeframe"):
                try:
                    problem = check_timeframe_problem(tf, chk)
                except ValueError:
                    continue  # bad spelling: already reported on the key itself
                if problem:
                    problems.append(f"parameters: {problem}")
        if ("options" in types and p.hedge_strikes_away is None
                and {"credit", "debit"} & set(p.values("spread_type"))):
            # long_option buys one ATM option: it has no OTM leg to place.
            problems.append(
                "parameters.hedge_strikes_away is required when an options "
                "instrument is configured with spread_type credit or debit")
        if "futures_hedged" in types:
            if p.hedge_mode is None:
                problems.append(
                    "parameters.hedge_mode is required when a futures_hedged "
                    "instrument is configured")
            else:
                modes = p.values("hedge_mode")
                if "strikes" in modes and p.hedge_otm_strikes is None:
                    problems.append(
                        "parameters.hedge_otm_strikes is required when hedge_mode "
                        "includes strikes")
                if "pct" in modes and p.hedge_otm_pct is None:
                    problems.append(
                        "parameters.hedge_otm_pct is required when hedge_mode "
                        "includes pct")
        if types & {"futures", "options"} and True in p.values("roll_on_force_close"):
            # The roll must land in a later contract (bot: fc < days_to_expiry).
            bad = sorted({(d, f) for d in p.values("days_to_expiry")
                          for f in p.values("force_close_before_days_remain_expiry")
                          if d is not None and f is not None and f >= d})
            for d, f in bad:
                problems.append(
                    f"parameters: roll_on_force_close needs "
                    f"force_close_before_days_remain_expiry < days_to_expiry, got {f} "
                    f">= {d}")
        seen = set()
        for i in self.instrument_list:
            k = (i.symbol, i.instrument_type)
            if k in seen:
                problems.append(
                    f"duplicate instrument {i.symbol} / {i.instrument_type}: each "
                    "(symbol, instrument_type) may appear once")
            seen.add(k)
        if problems:
            raise ValueError("; ".join(problems))
        return self


# ---------------------------------------------------------------------------
# Grid expansion
# ---------------------------------------------------------------------------

# Fixed key order: the expansion order and the combo_id order.
_GRID_KEYS = ("timeframe", "sma_period", "atr_period", "atr_multiplier",
              "stop_check_timeframe", "days_to_expiry", "hedge_strikes_away",
              "spread_type", "hedge_mode", "hedge_otm_strikes", "hedge_otm_pct",
              "signal_source", "roll_days_before_expiry", "adjustment",
              "force_close_before_days_remain_expiry", "roll_on_force_close",
              "enable_long_sma_filter", "long_sma_filter_period",
              "enable_long_positions", "enable_short_positions",
              "exit_rule", "ma_type", "entry_mode",
              "use_momentum_filter", "momentum_points", "momentum_method")

_FUTURES_HEDGE_KEYS = {"hedge_mode", "hedge_otm_strikes", "hedge_otm_pct"}
_FUTURES_ONLY_KEYS = {"signal_source", "roll_days_before_expiry", "adjustment",
                      "roll_on_force_close"}
_APPLIES = {
    "options": (set(_GRID_KEYS) - _FUTURES_HEDGE_KEYS
                - (_FUTURES_ONLY_KEYS - {"roll_on_force_close"})),
    "futures": set(_GRID_KEYS) - _FUTURES_HEDGE_KEYS - {"hedge_strikes_away", "spread_type"},
    "spot": set(_GRID_KEYS) - _FUTURES_HEDGE_KEYS - _FUTURES_ONLY_KEYS - {
        "days_to_expiry", "hedge_strikes_away", "spread_type",
        "force_close_before_days_remain_expiry"},
    "futures_hedged": (set(_GRID_KEYS) - _FUTURES_ONLY_KEYS
                       - {"hedge_strikes_away", "spread_type"}),
}


def fmt_num(x) -> str:
    """Shortest number form for combo_id: 3.0 → '3', 2.5 → '2.5'."""
    if isinstance(x, float):
        if math.isfinite(x) and x.is_integer() and abs(x) < 1e16:
            return str(int(x))
        return repr(x)
    return str(x)


@dataclass(frozen=True)
class Params:
    """One combination of strategy parameters for one instrument type."""

    timeframe: str
    sma_period: int
    atr_period: int
    atr_multiplier: float
    days_to_expiry: int | None = None
    hedge_strikes_away: int | None = None
    force_close_before_days_remain_expiry: int | None = None
    enable_long_sma_filter: bool = False
    long_sma_filter_period: int | None = None
    enable_long_positions: bool = True
    enable_short_positions: bool = True
    stop_check_timeframe: str = DEFAULT_STOP_CHECK   # after the originals: keeps positional use stable
    spread_type: str | None = None                   # options: credit, debit or long_option
    hedge_mode: str | None = None                    # futures_hedged only (§7d)
    hedge_otm_strikes: int | None = None             # hedge_mode strikes only
    hedge_otm_pct: float | None = None               # hedge_mode pct only
    signal_source: str | None = None                 # futures: index or continuous_future
    roll_days_before_expiry: int | None = None       # continuous_future only (§3)
    adjustment: str | None = None                    # continuous_future only: add or ratio
    roll_on_force_close: bool | None = None          # futures and options (§8)
    exit_rule: str = DEFAULT_EXIT_RULE               # trailing_atr or one of the close-based rules
    ma_type: str = "sma"                             # sma or ema (trigger and slow MA)
    entry_mode: str = "cross"                        # cross (SMA crossover) or state (price beyond the line while flat)
    use_momentum_filter: bool = False                # entry also needs the last N points rising (LONG) / falling (SHORT)
    momentum_points: int | None = None               # N (2-10), momentum filter only
    momentum_method: str | None = None               # strict_closes, net_closes or highs_lows, momentum filter only

    @property
    def continuous(self) -> bool:
        return self.signal_source == "continuous_future"

    @property
    def warmup_candles(self) -> int:
        need = max(self.sma_period, self.atr_period * 3)
        if self.enable_long_sma_filter or self.exit_rule == "close_below_slow_sma":
            need = max(need, self.long_sma_filter_period)
        return need

    @property
    def combo_id(self) -> str:
        """Every applicable parameter, defaults included, so the id alone says what ran.

        Only parameters that do nothing for the cell are left out: the ATR
        stop settings when another exit rule replaces the ATR stop, the roll
        settings on the index signal, the hedge distance of a long option.
        """
        atr_stop = self.exit_rule == DEFAULT_EXIT_RULE
        parts = [f"tf{self.timeframe}", f"sma{self.sma_period}"]
        if atr_stop or self.hedge_mode == "stop":
            parts += [f"atr{self.atr_period}", f"mult{fmt_num(self.atr_multiplier)}"]
        if atr_stop:
            parts.append(f"chk{self.stop_check_timeframe}")
        if self.days_to_expiry is not None:
            parts.append(f"dte{self.days_to_expiry}")
        if self.signal_source is not None:
            if self.continuous:
                parts.append(f"cf{self.roll_days_before_expiry}")
                parts.append(self.adjustment or "add")
            else:
                parts.append("sigidx")
        if self.hedge_strikes_away is not None:
            parts.append(f"hedge{self.hedge_strikes_away}")
        if self.spread_type is not None:
            parts.append({"credit": "credit", "debit": "debit",
                          "long_option": "longopt"}[self.spread_type])
        if self.hedge_mode == "strikes":
            parts.append(f"fhs{self.hedge_otm_strikes}")
        elif self.hedge_mode == "pct":
            parts.append(f"fhp{fmt_num(self.hedge_otm_pct)}")
        elif self.hedge_mode == "stop":
            parts.append("fhstop")
        if self.force_close_before_days_remain_expiry is not None:
            parts.append(f"fcbd{self.force_close_before_days_remain_expiry}")
        if self.roll_on_force_close is not None:
            parts.append("rollfc" if self.roll_on_force_close else "norollfc")
        parts.append(f"lsma{self.long_sma_filter_period}" if self.enable_long_sma_filter
                     else "nolsma")
        tag = EXIT_RULE_TAGS[self.exit_rule]
        if self.exit_rule == "close_below_slow_sma":
            tag += str(self.long_sma_filter_period)  # the slow MA length is part of the rule
        parts.append(tag)
        parts.append(f"ma{self.ma_type}")
        parts.append(f"entry{self.entry_mode}")
        if self.use_momentum_filter:  # absent = off, so existing ids do not change
            parts.append(f"mom{self.momentum_points}{MOMENTUM_TAGS[self.momentum_method]}")
        if not self.enable_short_positions:
            parts.append("longonly")
        elif not self.enable_long_positions:
            parts.append("shortonly")
        else:
            parts.append("bothdir")
        return "_".join(parts)


@dataclass(frozen=True)
class Cell:
    """One sweep cell: an instrument and one parameter combination."""

    instrument: (OptionsInstrument | FuturesInstrument | SpotInstrument
                 | FuturesHedgedInstrument)
    params: Params
    number: int = 0   # 1-based position in the run; summary.csv's `cell` column
    total: int = 0    # cells in the run (sets the zero-padding width)

    @property
    def combo_id(self) -> str:
        return self.params.combo_id

    @property
    def folder_name(self) -> str:
        """`001_<combo_id>`: the cell number first, so a summary row is easy to find."""
        width = max(3, len(str(self.total)))
        return f"{self.number:0{width}d}_{self.combo_id}"

    @property
    def label(self) -> str:
        return f"{self.instrument.folder}/{self.folder_name}"


def expand_grid(cfg: RunConfig) -> list[Cell]:
    """Every (instrument × applicable combination), instrument-major, deterministic."""
    cells: list[Cell] = []
    problems: list[str] = []
    for inst in cfg.instrument_list:
        applies = _APPLIES[inst.instrument_type]
        keys = [k for k in _GRID_KEYS if k in applies]
        value_lists = [cfg.parameters.values(k) for k in keys]
        seen: dict[Params, None] = {}
        for combo in itertools.product(*value_lists):
            kv = dict(zip(keys, combo))
            if not (kv["enable_long_positions"] or kv["enable_short_positions"]):
                continue  # both directions off: could never trade
            if not kv["enable_long_sma_filter"]:
                # the slow-MA exit still needs its period
                if kv["exit_rule"] != "close_below_slow_sma":
                    kv["long_sma_filter_period"] = None
            if not kv["use_momentum_filter"]:
                # The momentum settings only matter when the filter is on.
                kv["momentum_points"] = kv["momentum_method"] = None
            if kv["exit_rule"] != "trailing_atr":
                # No ATR stop runs: its settings collapse (to the first grid value) so identical cells dedupe.
                # futures_hedged hedge_mode=stop still reads atr_multiplier.
                if kv.get("hedge_mode") != "stop":
                    kv["atr_multiplier"] = cfg.parameters.values("atr_multiplier")[0]
                    kv["atr_period"] = cfg.parameters.values("atr_period")[0]
                kv["stop_check_timeframe"] = DEFAULT_STOP_CHECK
            if kv.get("signal_source") == "index":
                # Roll settings only shape the continuous series.
                kv["roll_days_before_expiry"] = None
                kv["adjustment"] = None
            if kv.get("spread_type") == "long_option":
                # One bought ATM option: no OTM leg, so the hedge distance
                # collapses and identical cells dedupe.
                kv["hedge_strikes_away"] = None
            if "hedge_mode" in kv:
                # Each mode keeps only its own value key, so unused values collapse.
                if kv["hedge_mode"] != "strikes":
                    kv["hedge_otm_strikes"] = None
                if kv["hedge_mode"] != "pct":
                    kv["hedge_otm_pct"] = None
                elif kv["hedge_otm_pct"] is not None:
                    kv["hedge_otm_pct"] = float(kv["hedge_otm_pct"])
            kv["atr_multiplier"] = float(kv["atr_multiplier"])
            kv["stop_check_timeframe"] = canonical_timeframe(kv["stop_check_timeframe"])
            seen.setdefault(Params(**kv), None)
        if not seen:
            problems.append(
                f"{inst.folder}: every combination has both enable_long_positions and "
                "enable_short_positions false, so nothing can trade")
        ids: dict[str, Params] = {}
        for params in seen:
            cid = params.combo_id
            if cid in ids:
                problems.append(
                    f"{inst.folder}: two combinations produce combo_id {cid!r}")
                continue
            ids[cid] = params
            cells.append(Cell(inst, params))
    if problems:
        raise ConfigError(problems)
    return [replace(c, number=n, total=len(cells)) for n, c in enumerate(cells, 1)]


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

def _clean_loc(loc: tuple) -> str:
    """Drop pydantic's union-branch tags so locations read like config paths."""
    out = ""
    for i, part in enumerate(loc):
        if isinstance(part, int):
            out += f"[{part}]"
            continue
        if ("[" in part or part.startswith("constrained-") or part.startswith("function-")
                or part in ("int", "float", "bool", "str")):
            continue
        if i > 0 and isinstance(loc[i - 1], int) and part in ("options", "futures", "spot",
                                                         "futures_hedged"):
            continue  # discriminator tag of instrument_list[i]
        out += f".{part}" if out else part
    return out


def _format_validation_error(e: ValidationError) -> list[str]:
    problems = []
    errors = e.errors()
    locs_with_other = {_clean_loc(err["loc"]) for err in errors
                       if err["msg"] != "Input should be a valid list"}
    for err in errors:
        loc = _clean_loc(err["loc"])
        msg = err["msg"]
        if msg == "Input should be a valid list" and loc in locs_with_other:
            continue  # the scalar branch already explains it
        if err["type"] == "extra_forbidden":
            msg = "unknown key (or a key that doesn't apply to this instrument_type)"
        elif err["type"] == "missing":
            msg = "required key is missing"
        if msg.startswith("Value error, "):
            msg = msg[len("Value error, "):]
        if ";" in msg and not loc:
            problems.extend(m.strip() for m in msg.split(";"))
        else:
            problems.append(f"{loc}: {msg}" if loc else msg)
    # Union branches repeat the same location; keep the first message per loc+msg.
    return list(dict.fromkeys(problems))


def parse_config(data: dict, source: str | None = None) -> RunConfig:
    try:
        return RunConfig.model_validate(data)
    except ValidationError as e:
        raise ConfigError(_format_validation_error(e), source) from None


def load_config(path: str | Path) -> tuple[RunConfig, list[Cell]]:
    data = load_yaml(path)
    cfg = parse_config(data, str(path))
    try:
        cells = expand_grid(cfg)
    except ConfigError as e:
        raise ConfigError(e.problems, str(path)) from None
    return cfg, cells
