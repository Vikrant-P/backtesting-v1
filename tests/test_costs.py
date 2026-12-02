"""Cost model (spec §9). Expected values are hand-worked per order; totals are
written as sums of the same rounded literals the engine sums."""

from __future__ import annotations

from backtest_bot.costs import BUY, SELL, order_costs, trade_costs


def test_options_order_hand_worked():
    # SELL 150 × 75 = 11,250: STT 16.875 → 17 (half-up), txn 3.997125 → 4.00,
    # SEBI 0.01125 → 0.01, GST 0.18 × 24.01 = 4.3218 → 4.32
    c = order_costs("options", 150.0, 75, SELL)
    assert (c.brokerage, c.stt, c.transaction, c.sebi, c.stamp, c.gst) == (
        20.0, 17.0, 4.0, 0.01, 0.0, 4.32)


def test_options_spread_four_orders():
    c = trade_costs([("options", 150.0, 75, SELL), ("options", 120.0, 75, BUY),
                     ("options", 90.0, 75, BUY), ("options", 60.0, 75, SELL)])
    assert c.brokerage == 80.0
    assert c.stt == 17.0 + 7.0               # 16.875 → 17; 0.0015 × 4500 = 6.75 → 7
    assert c.stamp == 0.27 + 0.2             # 0.47000000000000003, not 0.47
    assert c.stamp == 0.47000000000000003


def test_futures_brokerage_capped_and_float_trap():
    c = order_costs("futures", 10000.0, 75, BUY)   # turnover 750,000
    assert c.brokerage == 20.0
    # 0.0000183 × 750000 lands an ulp above 13.725 and rounds to 13.73
    assert c.transaction == 13.73
    assert c.stt == 0.0 and c.stamp == 15.0


def test_futures_small_turnover_brokerage():
    c = order_costs("futures", 200.0, 50, BUY)     # turnover 10,000 → 0.03% = 3.0
    assert c.brokerage == 3.0 and c.transaction == 0.18 and c.sebi == 0.01


def test_futures_stt_sell_only():
    assert order_costs("futures", 10000.0, 75, SELL).stt == 375.0
    assert order_costs("futures", 10000.0, 75, SELL).stamp == 0.0


def test_spot_stt_both_sides_and_flat_brokerage():
    buy = order_costs("spot", 1000.0, 100, BUY)    # turnover 100,000
    sell = order_costs("spot", 1000.0, 100, SELL)
    assert buy.brokerage == sell.brokerage == 10.0
    assert buy.stt == sell.stt == 100.0
    assert buy.stamp == 15.0 and sell.stamp == 0.0


def test_stt_half_up():
    # 0.0015 × 2 × 1500 = 4.5 → 5 (banker's rounding would give 4)
    assert order_costs("options", 2.0, 1500, SELL).stt == 5.0


def test_costs_off_are_zero():
    c = trade_costs([("futures", 100.0, 50, BUY), ("futures", 110.0, 50, SELL)],
                    enabled=False)
    assert c.total == 0.0 and c.brokerage == 0.0


def test_total_summation_order():
    c = trade_costs([("futures", 200.0, 50, BUY), ("futures", 195.0, 50, SELL)])
    assert c.total == c.brokerage + c.stt + c.transaction + c.sebi + c.stamp + c.gst
