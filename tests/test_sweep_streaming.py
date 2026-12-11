"""`run_sweep(collect=False)`: results go to `on_done` only and are not retained."""

from __future__ import annotations

import pytest

from backtest_bot.config import expand_grid, parse_config
from backtest_bot.data import connect_readonly
from backtest_bot.sweep import run_sweep
from conftest import make_cfg
from test_engine import SPOT, D
from test_exit_rules import world


@pytest.mark.parametrize("workers", [1, 3])
def test_collect_false_streams_every_cell_and_returns_nothing(market, workers):
    db = world(market, False)
    cfg = parse_config(make_cfg(db, SPOT, parameters={"sma_period": [2, 3, 4]},
                                workers=workers))
    cells = expand_grid(cfg)
    seen = []
    con = connect_readonly(db)
    try:
        kept = run_sweep(con, cfg, cells, on_done=lambda r: seen.append(r.cell.number),
                         collect=False)
        full = run_sweep(con, cfg, cells)
    finally:
        con.close()
    assert kept == []
    assert sorted(seen) == [1, 2, 3]
    assert [r.cell.number for r in full] == [1, 2, 3]   # the default still returns them
