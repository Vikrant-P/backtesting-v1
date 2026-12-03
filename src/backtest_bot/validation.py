"""Startup data validation (spec §2 "Startup validation", §11 warm-up).

Every problem is collected; the run aborts before any cell starts (exit 2).
Warm-up shortfalls are warnings only.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta

from backtest_bot import continuous, data
from backtest_bot.config import Cell, RunConfig


class DataValidationError(Exception):
    def __init__(self, problems: list[str]):
        self.problems = problems
        lines = [f"Startup validation failed — {len(problems)} problem(s):"]
        lines += [f"  {i}. {p}" for i, p in enumerate(problems, 1)]
        super().__init__("\n".join(lines))


def _as_date(v) -> date:
    return v.date() if isinstance(v, datetime) else v


def _covers(bounds, start: date, end: date) -> bool:
    lo, hi, n = bounds
    return bool(n) and _as_date(lo) <= start and _as_date(hi) >= end


def _describe(bounds) -> str:
    lo, hi, n = bounds
    if not n:
        return "no rows"
    return f"{_as_date(lo)} → {_as_date(hi)} ({n} rows)"


def validate_coverage(con, cfg: RunConfig, cells: list[Cell]) -> None:
    """Raise DataValidationError listing every coverage problem found."""
    start, end = cfg.start_date, cfg.end_date
    want = f"coverage {start} → {end}"
    problems: list[str] = []
    timeframes_by_inst: dict[tuple, list[str]] = {}
    roll_days_by_inst: dict[tuple, int] = {}
    for c in cells:
        key = (c.instrument.symbol, c.instrument.instrument_type)
        if c.params.continuous:
            # Signals and bars come from the futures table, not cash (spec §3).
            roll_days_by_inst[key] = max(roll_days_by_inst.get(key, 0),
                                         c.params.roll_days_before_expiry)
            continue
        tfs = timeframes_by_inst.setdefault(key, [])
        if c.params.timeframe not in tfs:
            tfs.append(c.params.timeframe)

    checked_cash: set[tuple[str, str]] = set()
    for inst in cfg.instrument_list:
        sym, itype = inst.symbol, inst.instrument_type
        tag = f"[{sym} {itype}]"
        available = data.timeframes_available(con, sym)
        tfs = timeframes_by_inst.get((sym, itype))
        for tf in (tfs + [data.BREACH_TIMEFRAME]) if tfs else []:
            if (sym, tf) in checked_cash:
                continue
            checked_cash.add((sym, tf))
            if tf not in available:
                problems.append(
                    f"{tag} cash timeframe {tf!r}: no rows (available: "
                    f"{', '.join(available) or 'none'})")
                continue
            b = data.cash_bounds(con, sym, tf)
            if not _covers(b, start, end):
                problems.append(f"{tag} cash {tf}: expected {want}, got {_describe(b)}")
        for kind in data.CONTRACT_KINDS[itype]:
            b = data.derivative_bounds(con, kind, sym)
            if not _covers(b, start, end):
                problems.append(f"{tag} {kind} table: expected {want}, got {_describe(b)}")
            b = data.expiry_bounds(con, kind, sym)
            if not _covers(b, start, end):
                problems.append(
                    f"{tag} {data.EXPIRY_TABLES[kind]}: expected {want}, got {_describe(b)}")
        roll_days = roll_days_by_inst.get((sym, itype))
        if roll_days is not None:
            # The series needs a contract whose roll date is after end_date.
            lo, hi, n = data.expiry_bounds(con, "futures", sym)
            need = end + timedelta(days=roll_days)
            if n and _as_date(hi) <= need:
                problems.append(
                    f"{tag} continuous_future: future_expiries must reach past {need} "
                    f"(end_date + roll_days_before_expiry {roll_days}), last is {_as_date(hi)}")
    if problems:
        raise DataValidationError(problems)


def warmup_warnings(con, cfg: RunConfig, cells: list[Cell],
                    series: dict | None = None) -> list[str]:
    """One warning per cell whose warm-up history before start_date is short.
    Continuous-series cells count the candles of their built series."""
    if series is None:
        series = continuous.load_all(con, cfg, cells)
    warnings = []
    counts: dict[tuple, int] = {}
    start = datetime.combine(cfg.start_date, datetime.min.time())
    for c in cells:
        skey = continuous.series_key(c)
        if skey is not None:
            key = skey
            if key not in counts:
                counts[key] = sum(1 for t in series[skey].candles.ts if t < start)
        else:
            key = (c.instrument.symbol, c.params.timeframe)
            if key not in counts:
                counts[key] = data.count_before(con, *key, cfg.start_date)
        need, have = c.params.warmup_candles, counts[key]
        if have < need:
            warnings.append(
                f"WARNING {c.label}: needs {need} warm-up candles before "
                f"{cfg.start_date}, found {have} — the first {need - have} in-window "
                "candle(s) cannot signal")
    return warnings
