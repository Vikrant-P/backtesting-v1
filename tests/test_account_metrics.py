"""Sizing and equity (spec §7c) and summary metrics (spec §12)."""

from __future__ import annotations

import math
from datetime import datetime, timedelta

import pytest

from backtest_bot.account import Account, size_lots
from backtest_bot.metrics import drawdown_episodes, equity_curve, max_drawdown

T = datetime(2021, 1, 4, 9, 15)


def lots(equity, margin, util=0.8, max_lots=None, dynamic=True, lot_size=3):
    return size_lots(dynamic=dynamic, lot_size=lot_size, max_lots=max_lots,
                     margin_utilization=util, equity=equity, margin_per_lot=margin)


def test_spec_worked_example_futures():
    margin = 0.12 * 26000 * 65
    assert margin == pytest.approx(202800)
    assert lots(500000, margin) == 1
    assert lots(190000, margin) == 0          # → insufficient_margin


def test_max_lots_cap_and_fixed_mode():
    assert lots(10_000_000, 100000) == 80
    assert lots(10_000_000, 100000, max_lots=10) == 10
    assert lots(1.0, 1e9, dynamic=False) == 3  # fixed lot_size, no margin check


def test_non_positive_margin_or_equity_sizes_zero():
    assert lots(100000, 0.0) == 0
    assert lots(-5.0, 100.0) == 0


def test_equity_lookahead_guard():
    acc = Account(100000.0)
    acc.record(T + timedelta(minutes=1), 500.0)   # exit fill matched one minute later
    assert acc.equity_at(T) == 100000.0           # not yet known at T
    assert acc.equity_at(T + timedelta(minutes=1)) == 100500.0


# --- metrics ---------------------------------------------------------------------

class R:
    def __init__(self, net, exit_ts):
        self.net_pnl, self.exit_ts = net, exit_ts


def curve(*nets, start=100.0):
    return equity_curve(start, [R(n, T + timedelta(hours=i + 1)) for i, n in enumerate(nets)])


def test_equity_curve_seed_and_cumulative():
    c = curve(10, -5)
    assert c == [(None, 100.0), (T + timedelta(hours=1), 110.0), (T + timedelta(hours=2), 105.0)]


def test_max_drawdown_absolute():
    assert max_drawdown(curve(10, -30, 5, 40)) == 30.0


def test_drawdown_episodes_rules():
    # 100 → 110 → 80 → 110 (equality closes) → 100 (fresh episode, censored)
    eps = drawdown_episodes(curve(10, -30, 30, -10))
    assert len(eps) == 2
    (pk1, tr1, s1, e1), (pk2, tr2, s2, e2) = eps
    assert (pk1, tr1) == (110.0, 80.0) and s1 == T + timedelta(hours=1) and e1 == T + timedelta(hours=3)
    assert (pk2, tr2) == (110.0, 100.0) and s2 == T + timedelta(hours=1)
    assert e2 == T + timedelta(hours=4)


def test_seed_peak_episode_starts_at_first_exit():
    eps = drawdown_episodes(curve(-10, 5))
    assert eps[0][2] == T + timedelta(hours=1)


def test_no_episodes_on_monotonic_curve():
    assert drawdown_episodes(curve(1, 2, 3)) == []
    assert math.isclose(max_drawdown(curve(1, 2, 3)), 0.0)
