"""Account equity and position sizing (spec §7c)."""

from __future__ import annotations

import math
from datetime import datetime


class Account:
    """Realised-P&L account for one sweep cell.

    The account is always flat at entry (one position at a time), so realised
    P&L is the whole account. A trade's P&L counts towards an entry only when
    its exit fill timestamp is at or before that entry (look-ahead guard).
    """

    def __init__(self, starting_capital: float):
        self.starting_capital = starting_capital
        self._closed: list[tuple[datetime, float]] = []

    def record(self, exit_fill_ts: datetime, net_pnl: float) -> None:
        self._closed.append((exit_fill_ts, net_pnl))

    def equity_at(self, entry_ts: datetime) -> float:
        eq = self.starting_capital
        for ts, net in self._closed:
            if ts <= entry_ts:
                eq += net
        return eq


def size_lots(*, dynamic: bool, lot_size: int, max_lots: int | None,
              margin_utilization: float | None, equity: float,
              margin_per_lot: float) -> int:
    """Lots for one entry. Fixed `lot_size` when sizing is off; otherwise
    floor(equity × utilization / margin per lot), capped at max_lots. 0 means
    the entry is skipped as insufficient_margin."""
    if not dynamic:
        return lot_size
    if not margin_per_lot > 0 or equity <= 0:
        return 0
    lots = math.floor(equity * margin_utilization / margin_per_lot)
    if max_lots is not None:
        lots = min(lots, max_lots)
    return max(lots, 0)
