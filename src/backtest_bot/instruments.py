"""Execution vehicles (spec §6, §7, §7b, §7c): how each instrument type fills,
how much margin one lot needs, and its gross P&L and chargeable orders.

The underlying's spot price decides everything; these classes only read
derivative prices to record fills.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date, datetime

from backtest_bot import data
from backtest_bot.config import Cell
from backtest_bot.costs import BUY, SELL
from backtest_bot.signals import LONG, SHORT, Signal, initial_stop


@dataclass
class Leg:
    side: str                    # side at entry: "buy" or "sell"
    entry_price: float
    option_type: str | None = None
    strike: float | None = None
    expiry: date | None = None
    exit_price: float | None = None


@dataclass
class EntryFill:
    legs: list[Leg]              # legs[0]: short leg / future / only leg; legs[1]: hedge leg
    expiry: date | None
    margin_per_lot: float
    units_per_lot: int


@dataclass
class ExitFill:
    prices: list[float]          # per leg, same order as EntryFill.legs
    fill_ts: datetime            # latest matched minute (equity look-ahead guard)


@dataclass
class ExitMiss:
    partial_prices: list[float | None] = field(default_factory=list)


# Unrealised gross P&L of an open position, given a 5m bar's close time and the
# underlying's close on that bar (spec §12 "Mark-to-market drawdown").
Marker = Callable[[datetime, float], float]


class AsOf:
    """Last known price at or before a time, read from a ts-ordered series.

    Queries must come in non-decreasing time order. Before the first row the
    price is `default` (the leg's entry price, so that leg contributes 0).
    """

    def __init__(self, ts: list[datetime], prices: list[float], default: float):
        self.ts, self.prices, self.i, self.last = ts, prices, 0, default

    def at(self, t: datetime) -> float:
        ts, n = self.ts, len(self.ts)
        while self.i < n and ts[self.i] <= t:
            self.last = self.prices[self.i]
            self.i += 1
        return self.last


def _entry_side(direction: str) -> str:
    return BUY if direction == LONG else SELL


def _flip(side: str) -> str:
    return SELL if side == BUY else BUY


class Vehicle:
    instrument_type: str

    def __init__(self, cell: Cell, con, lookahead: int):
        self.cell = cell
        self.inst = cell.instrument
        self.params = cell.params
        self.con = con
        self.lookahead = lookahead

    def resolve_entry(self, sig: Signal) -> EntryFill | None:
        raise NotImplementedError

    def resolve_exit(self, fill: EntryFill, direction: str, exit_ts: datetime,
                     exit_underlying: float) -> ExitFill | ExitMiss:
        raise NotImplementedError

    def marker(self, fill: EntryFill, direction: str, quantity: int,
               entry_ts: datetime, until: datetime | None) -> Marker:
        """Values the open position at each 5m bar close. Derivative legs read
        minute closes with ts <= the bar's close time (minute rows are stamped
        at their close), carrying the last price forward; `until` bounds the
        price history loaded (the day after the force-close day)."""
        raise NotImplementedError

    def gross_pnl(self, direction: str, fill: EntryFill, prices: list[float],
                  quantity: int) -> float:
        # futures and spot: one leg
        entry, exit_ = fill.legs[0].entry_price, prices[0]
        if direction == LONG:
            return (exit_ - entry) * quantity
        return (entry - exit_) * quantity

    def cost_orders(self, fill: EntryFill, prices: list[float],
                    quantity: int) -> list[tuple[str, float, int, str]]:
        """Chargeable orders, in §9 order: (rate_type, price, quantity, side)."""
        leg, t = fill.legs[0], self.instrument_type
        return [(t, leg.entry_price, quantity, leg.side),
                (t, prices[0], quantity, _flip(leg.side))]


class OptionsVehicle(Vehicle):
    """A two-leg vertical spread (spec §6). legs[0] is the ATM leg, legs[1] the
    leg `hedge_strikes_away` listed strikes OTM of it (lower for PUT, higher
    for CALL).

    credit (default): bull put spread on LONG, bear call spread on SHORT;
                      ATM sold, OTM bought.
    debit:            bull call spread on LONG, bear put spread on SHORT;
                      ATM bought, OTM sold.
    """

    instrument_type = "options"

    @property
    def debit(self) -> bool:
        return self.params.spread_type == "debit"

    def resolve_entry(self, sig: Signal) -> EntryFill | None:
        sym, p = self.inst.symbol, self.params
        expiry = data.nearest_expiry(self.con, "options", sym, sig.entry_ts.date(),
                                     p.days_to_expiry)
        if expiry is None:
            return None
        opt = "PUT" if (sig.direction == LONG) != self.debit else "CALL"
        anchor = data.option_anchor(self.con, sym, expiry, opt, sig.entry_ts,
                                    self.lookahead)
        if anchor is None:
            return None
        strikes = data.strikes_at(self.con, sym, expiry, opt, anchor)
        if not strikes:
            return None
        spot = sig.entry_ref_price
        atm_strike = min(strikes, key=lambda s: (abs(s - spot), s))  # tie → lower
        i = strikes.index(atm_strike)
        j = i - p.hedge_strikes_away if opt == "PUT" else i + p.hedge_strikes_away
        if j < 0 or j >= len(strikes):
            return None
        otm_strike = strikes[j]
        # Both legs fill at the same anchor minute, so read order has no effect
        # (the spec's "bought leg first" is a live-order rule).
        otm = data.option_price(self.con, sym, expiry, opt, otm_strike, anchor, 0)
        if otm is None:
            return None
        atm = data.option_price(self.con, sym, expiry, opt, atm_strike, anchor, 0)
        if atm is None:
            return None
        mult = self.inst.contract_multiplier
        if self.debit:
            net_debit = atm.price - otm.price
            if not net_debit > 0:
                return None  # stale/crossed quotes: no real debit to pay
            margin_per_lot = net_debit * mult
        else:
            margin_per_lot = abs(atm_strike - otm_strike) * mult
        atm_side = BUY if self.debit else SELL
        return EntryFill(
            legs=[Leg(atm_side, atm.price, opt, atm_strike, expiry),
                  Leg(_flip(atm_side), otm.price, opt, otm_strike, expiry)],
            expiry=expiry,
            margin_per_lot=margin_per_lot,
            units_per_lot=mult,
        )

    def resolve_exit(self, fill, direction, exit_ts, exit_underlying):
        args = (self.con, self.inst.symbol, fill.expiry, fill.legs[0].option_type)
        # Exit order: the sold leg is bought back first, then the bought leg is
        # sold; each with the full window. Prices come back in legs order.
        order = sorted(range(len(fill.legs)), key=lambda k: fill.legs[k].side != SELL)
        prices: list[float | None] = [None] * len(fill.legs)
        latest = None
        for k in order:
            px = data.option_price(*args, fill.legs[k].strike, exit_ts, self.lookahead)
            if px is None:
                return ExitMiss(prices)
            prices[k] = px.price
            latest = px.ts if latest is None else max(latest, px.ts)
        return ExitFill(prices, latest)

    def marker(self, fill, direction, quantity, entry_ts, until):
        legs = [AsOf(*data.option_series(self.con, self.inst.symbol, fill.expiry,
                                         leg.option_type, leg.strike, entry_ts, until),
                     leg.entry_price)
                for leg in fill.legs]
        return lambda t, _u: self.gross_pnl(direction, fill,
                                            [leg.at(t) for leg in legs], quantity)

    def gross_pnl(self, direction, fill, prices, quantity):
        # By each leg's own side (the direction is already in the legs):
        # (net credit at entry − net debit at exit) × quantity, where a sold leg
        # counts +price and a bought leg −price. For a credit spread this is
        # ((short − hedge)_entry − (short − hedge)_exit) × quantity, op for op.
        def net(px: list[float]) -> float:
            total = 0.0
            for leg, x in zip(fill.legs, px):
                total = total + x if leg.side == SELL else total - x
            return total
        return (net([leg.entry_price for leg in fill.legs]) - net(prices)) * quantity

    def cost_orders(self, fill, prices, quantity):
        # Entry: bought leg first; exit: sold leg (bought back) first.
        entry = sorted(fill.legs, key=lambda leg: leg.side != BUY)
        exits = sorted(zip(fill.legs, prices), key=lambda lp: lp[0].side != SELL)
        return ([("options", leg.entry_price, quantity, leg.side) for leg in entry]
                + [("options", px, quantity, _flip(leg.side)) for leg, px in exits])


class LongOptionVehicle(Vehicle):
    """One bought ATM option (spec §6, `spread_type: long_option`): a CALL on
    LONG, a PUT on SHORT. Expiry and ATM rule as for the spreads; nothing is
    sold against it. The base `cost_orders` charges options rates for the buy
    at entry and the sell at exit."""

    instrument_type = "options"

    def resolve_entry(self, sig: Signal) -> EntryFill | None:
        sym, p = self.inst.symbol, self.params
        expiry = data.nearest_expiry(self.con, "options", sym, sig.entry_ts.date(),
                                     p.days_to_expiry)
        if expiry is None:
            return None
        opt = "CALL" if sig.direction == LONG else "PUT"
        anchor = data.option_anchor(self.con, sym, expiry, opt, sig.entry_ts,
                                    self.lookahead)
        if anchor is None:
            return None
        strikes = data.strikes_at(self.con, sym, expiry, opt, anchor)
        if not strikes:
            return None
        spot = sig.entry_ref_price
        strike = min(strikes, key=lambda s: (abs(s - spot), s))  # tie → lower, as spreads
        px = data.option_price(self.con, sym, expiry, opt, strike, anchor, 0)
        if px is None or not px.price > 0:
            return None  # no premium to pay: stale or corrupt quote
        mult = self.inst.contract_multiplier
        return EntryFill(
            legs=[Leg(BUY, px.price, opt, strike, expiry)],
            expiry=expiry,
            margin_per_lot=px.price * mult,   # the premium: the most it can lose
            units_per_lot=mult,
        )

    def resolve_exit(self, fill, direction, exit_ts, exit_underlying):
        leg = fill.legs[0]
        px = data.option_price(self.con, self.inst.symbol, fill.expiry, leg.option_type,
                               leg.strike, exit_ts, self.lookahead)
        if px is None:
            return ExitMiss([None])
        return ExitFill([px.price], px.ts)

    def marker(self, fill, direction, quantity, entry_ts, until):
        leg = fill.legs[0]
        series = AsOf(*data.option_series(self.con, self.inst.symbol, fill.expiry,
                                          leg.option_type, leg.strike, entry_ts, until),
                      leg.entry_price)
        return lambda t, _u: self.gross_pnl(direction, fill, [series.at(t)], quantity)

    def gross_pnl(self, direction, fill, prices, quantity):
        # Bought in both directions: a SHORT signal buys a put, so it gains when
        # the put's price rises.
        return (prices[0] - fill.legs[0].entry_price) * quantity


class FuturesVehicle(Vehicle):
    instrument_type = "futures"

    def resolve_entry(self, sig: Signal) -> EntryFill | None:
        sym = self.inst.symbol
        expiry = data.nearest_expiry(self.con, "futures", sym, sig.entry_ts.date(),
                                     self.params.days_to_expiry)
        if expiry is None:
            return None
        px = data.future_price(self.con, sym, expiry, sig.entry_ts, self.lookahead)
        if px is None:
            return None
        mult = self.inst.contract_multiplier
        return EntryFill(
            legs=[Leg(_entry_side(sig.direction), px.price, None, None, expiry)],
            expiry=expiry,
            margin_per_lot=self.inst.margin_pct * px.price * mult,
            units_per_lot=mult,
        )

    def resolve_exit(self, fill, direction, exit_ts, exit_underlying):
        px = data.future_price(self.con, self.inst.symbol, fill.expiry, exit_ts,
                               self.lookahead)
        if px is None:
            return ExitMiss([None])
        return ExitFill([px.price], px.ts)

    def marker(self, fill, direction, quantity, entry_ts, until):
        leg = AsOf(*data.future_series(self.con, self.inst.symbol, fill.expiry,
                                       entry_ts, until),
                   fill.legs[0].entry_price)
        return lambda t, _u: self.gross_pnl(direction, fill, [leg.at(t)], quantity)


class SpotVehicle(Vehicle):
    """The underlying itself; both fills are cash prices the engine already has (§7b)."""

    instrument_type = "spot"

    def resolve_entry(self, sig: Signal) -> EntryFill | None:
        price = sig.entry_ref_price
        if not price > 0:
            return None  # corrupt cash row
        return EntryFill(
            legs=[Leg(_entry_side(sig.direction), price)],
            expiry=None,
            margin_per_lot=price,
            units_per_lot=1,
        )

    def resolve_exit(self, fill, direction, exit_ts, exit_underlying):
        return ExitFill([exit_underlying], exit_ts)

    def marker(self, fill, direction, quantity, entry_ts, until):
        return lambda _t, u: self.gross_pnl(direction, fill, [u], quantity)


def nearest_strike(strikes: list[float], target: float, option_type: str) -> float:
    """The listed strike nearest `target`; a tie goes further out of the money
    (the lower strike for a put, the higher for a call)."""
    if option_type == "PUT":
        return min(strikes, key=lambda s: (abs(s - target), s))
    return min(strikes, key=lambda s: (abs(s - target), -s))


class FuturesHedgedVehicle(Vehicle):
    """A future plus a bought protective option (spec §7d): LONG buys the future
    and a put, SHORT sells the future and buys a call. Both on the futures expiry.

    legs[0] is the future, legs[1] the option. The strike comes from spot-derived
    values only (`hedge_mode`), never from option prices.
    """

    instrument_type = "futures_hedged"

    def hedge_strike(self, sig: Signal, strikes: list[float], opt: str) -> float | None:
        p, ref = self.params, sig.entry_ref_price
        if p.hedge_mode == "strikes":
            atm = min(strikes, key=lambda s: (abs(s - ref), s))  # tie → lower, as §6
            i = strikes.index(atm)
            j = i - p.hedge_otm_strikes if opt == "PUT" else i + p.hedge_otm_strikes
            return strikes[j] if 0 <= j < len(strikes) else None
        if p.hedge_mode == "pct":
            f = p.hedge_otm_pct / 100.0
            target = ref * (1.0 - f) if opt == "PUT" else ref * (1.0 + f)
        else:  # "stop"
            target = initial_stop(sig, p.atr_multiplier)
        return nearest_strike(strikes, target, opt)

    def resolve_entry(self, sig: Signal) -> EntryFill | None:
        sym, p = self.inst.symbol, self.params
        expiry = data.nearest_expiry(self.con, "futures", sym, sig.entry_ts.date(),
                                     p.days_to_expiry)
        if expiry is None:
            return None
        opt = "PUT" if sig.direction == LONG else "CALL"
        # The option rides the future's expiry; no chain on that date → skip.
        anchor = data.option_anchor(self.con, sym, expiry, opt, sig.entry_ts,
                                    self.lookahead)
        if anchor is None:
            return None
        strikes = data.strikes_at(self.con, sym, expiry, opt, anchor)
        if not strikes:
            return None
        strike = self.hedge_strike(sig, strikes, opt)
        if strike is None:
            return None
        # Fill order: hedge first (at the anchor), then the future.
        hedge = data.option_price(self.con, sym, expiry, opt, strike, anchor, 0)
        if hedge is None:
            return None
        fut = data.future_price(self.con, sym, expiry, sig.entry_ts, self.lookahead)
        if fut is None:
            return None
        mult = self.inst.contract_multiplier
        return EntryFill(
            legs=[Leg(_entry_side(sig.direction), fut.price, None, None, expiry),
                  Leg(BUY, hedge.price, opt, strike, expiry)],
            expiry=expiry,
            margin_per_lot=(self.inst.margin_pct * fut.price + hedge.price) * mult,
            units_per_lot=mult,
        )

    def resolve_exit(self, fill, direction, exit_ts, exit_underlying):
        sym, hedge_leg = self.inst.symbol, fill.legs[1]
        # Exit order: future first, then the hedge; each with the full window.
        fut = data.future_price(self.con, sym, fill.expiry, exit_ts, self.lookahead)
        if fut is None:
            return ExitMiss([None, None])
        hedge = data.option_price(self.con, sym, fill.expiry, hedge_leg.option_type,
                                  hedge_leg.strike, exit_ts, self.lookahead)
        if hedge is None:
            return ExitMiss([fut.price, None])
        return ExitFill([fut.price, hedge.price], max(fut.ts, hedge.ts))

    def marker(self, fill, direction, quantity, entry_ts, until):
        sym, fut_leg, hedge_leg = self.inst.symbol, fill.legs[0], fill.legs[1]
        fut = AsOf(*data.future_series(self.con, sym, fill.expiry, entry_ts, until),
                   fut_leg.entry_price)
        hedge = AsOf(*data.option_series(self.con, sym, fill.expiry, hedge_leg.option_type,
                                         hedge_leg.strike, entry_ts, until),
                     hedge_leg.entry_price)
        return lambda t, _u: self.gross_pnl(direction, fill, [fut.at(t), hedge.at(t)],
                                            quantity)

    def gross_pnl(self, direction, fill, prices, quantity):
        fe, he = fill.legs[0].entry_price, fill.legs[1].entry_price
        fx, hx = prices
        fut = (fx - fe) * quantity if direction == LONG else (fe - fx) * quantity
        return fut + (hx - he) * quantity

    def cost_orders(self, fill, prices, quantity):
        # Hedge bought, future opened; future closed, hedge sold (§9).
        fut, hedge = fill.legs
        return [("options", hedge.entry_price, quantity, BUY),
                ("futures", fut.entry_price, quantity, fut.side),
                ("futures", prices[0], quantity, _flip(fut.side)),
                ("options", prices[1], quantity, SELL)]


_VEHICLES = {"options": OptionsVehicle, "futures": FuturesVehicle, "spot": SpotVehicle,
             "futures_hedged": FuturesHedgedVehicle}


def make_vehicle(cell: Cell, con, lookahead: int) -> Vehicle:
    if cell.params.spread_type == "long_option":
        return LongOptionVehicle(cell, con, lookahead)
    return _VEHICLES[cell.instrument.instrument_type](cell, con, lookahead)
