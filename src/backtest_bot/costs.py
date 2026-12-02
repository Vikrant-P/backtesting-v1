"""Zerodha transaction costs (spec §9), charged per order then summed per charge.

Rounding: STT half-up to the rupee; transaction, SEBI, stamp and futures
brokerage `round(x, 2)`; GST on the already-rounded components. The order list
order is also the float summation order.
"""

from __future__ import annotations

import math
from dataclasses import dataclass

BUY, SELL = "buy", "sell"

CRORE = 10_000_000.0
SEBI_PER_CRORE = 10.0
GST_RATE = 0.18

# rate table: brokerage (flat or rate+cap), STT rate + sides, txn rate, stamp rate (buy only)
_RATES = {
    "options": dict(brokerage_flat=20.0, stt=0.0015, stt_sides=(SELL,),
                    txn=0.0003553, stamp=0.00003),
    "futures": dict(brokerage_rate=0.0003, brokerage_cap=20.0, stt=0.0005,
                    stt_sides=(SELL,), txn=0.0000183, stamp=0.00002),
    "spot": dict(brokerage_flat=10.0, stt=0.001, stt_sides=(BUY, SELL),
                 txn=0.0000307, stamp=0.00015),
}


@dataclass(frozen=True)
class Costs:
    brokerage: float
    stt: float
    transaction: float
    sebi: float
    stamp: float
    gst: float

    @property
    def total(self) -> float:
        return (self.brokerage + self.stt + self.transaction
                + self.sebi + self.stamp + self.gst)


ZERO = Costs(0.0, 0.0, 0.0, 0.0, 0.0, 0.0)


def _half_up(x: float) -> float:
    return float(math.floor(x + 0.5))


def order_costs(instrument_type: str, price: float, quantity: int, side: str) -> Costs:
    """Charges for one executed order. Turnover = price × quantity (the leg's own fill)."""
    r = _RATES[instrument_type]
    turnover = price * quantity
    if "brokerage_flat" in r:
        brokerage = r["brokerage_flat"]
    else:
        brokerage = round(min(r["brokerage_rate"] * turnover, r["brokerage_cap"]), 2)
    stt = _half_up(r["stt"] * turnover) if side in r["stt_sides"] else 0.0
    transaction = round(r["txn"] * turnover, 2)
    sebi = round(turnover * SEBI_PER_CRORE / CRORE, 2)
    stamp = round(r["stamp"] * turnover, 2) if side == BUY else 0.0
    gst = round(GST_RATE * (brokerage + sebi + transaction), 2)
    return Costs(brokerage, stt, transaction, sebi, stamp, gst)


def trade_costs(orders: list[tuple[str, float, int, str]],
                enabled: bool = True) -> Costs:
    """Sum of per-order charges for a trade's orders.

    Each order is (rate_type, price, quantity, side): `rate_type` picks the rate
    table ("options", "futures" or "spot"), so one trade can mix a futures leg
    and an option leg (spec §7d).
    """
    if not enabled:
        return ZERO
    per = [order_costs(t, p, q, s) for t, p, q, s in orders]
    return Costs(
        brokerage=sum(o.brokerage for o in per),
        stt=sum(o.stt for o in per),
        transaction=sum(o.transaction for o in per),
        sebi=sum(o.sebi for o in per),
        stamp=sum(o.stamp for o in per),
        gst=sum(o.gst for o in per),
    )
