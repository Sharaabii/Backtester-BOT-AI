"""
Narrow reproduction checks for the three confirmed defects plus the spread-warning
semantic mismatch.

These are read-only assertions that mirror the regression suites; they are intended
to be run before and after the fix to demonstrate the exact failure points.
"""
from __future__ import annotations

from datetime import datetime, timedelta

import pytest

from xauusd_bot.backtest import run_simulation
from xauusd_bot.broker import PaperBroker
from xauusd_bot.config import (
    AccountSettings,
    BacktestSettings,
    CostSettings,
    DataSettings,
    ExecutionSettings,
    OrderSettings,
    Settings,
    StrategySettings,
    validate_settings,
)
from xauusd_bot.market_data import BidAskCandle, Candle
from xauusd_bot.orders import PendingOrder

T0 = datetime(2025, 1, 6, 0, 0)
STEP = timedelta(minutes=5)


def candle(o, h, l, c, index=0):
    return Candle(T0 + index * STEP, o, h, l, c)


def bid_ask_candle(o, h, l, c, index=0, when=None):
    spread = 0.30
    ask = o + spread
    return BidAskCandle(
        open_time=when if when is not None else T0 + index * STEP,
        bid_open=o,
        bid_high=h,
        bid_low=l,
        bid_close=c,
        ask_open=ask,
        ask_high=h + spread,
        ask_low=l + spread,
        ask_close=c + spread,
        spread_close=spread,
        ask_volume=0.0,
        bid_volume=0.0,
    )


def make_settings_legacy():
    return validate_settings(
        Settings(
            instrument="XAUUSD",
            data=DataSettings(legacy_period_aggregation_enabled=True),
            account=AccountSettings(),
            orders=OrderSettings(),
            strategy=StrategySettings(
                confluence_tolerance_pips=5.0,
                confluence_entry_reference="midpoint",
                line_credit_ownership="monthly",
                order_sides=("BUY",),
                refresh_position_policy="close_all",
            ),
            execution=ExecutionSettings(),
            costs=CostSettings(spread_price=0.5),
            backtest=BacktestSettings(input_price_series="bid"),
            project_root=".",
        )
    )


def make_settings_bidask():
    return validate_settings(
        Settings(
            instrument="XAUUSD",
            data=DataSettings(legacy_period_aggregation_enabled=True),
            account=AccountSettings(),
            orders=OrderSettings(),
            strategy=StrategySettings(
                confluence_tolerance_pips=5.0,
                confluence_entry_reference="midpoint",
                line_credit_ownership="monthly",
                order_sides=("BUY",),
                refresh_position_policy="close_all",
            ),
            execution=ExecutionSettings(),
            costs=CostSettings(spread_price=0.5),
            backtest=BacktestSettings(input_price_series="bid"),
            project_root=".",
        )
    )

def _attach_real_mode_flag(settings, flag):
    """Attach a non-field attribute used only by the _cost_warnings path."""
    object.__setattr__(settings, "_real_mode", flag)
    return settings


def _cost_warnings(settings):
    from xauusd_bot.backtest import _cost_warnings as _impl
    return _impl(settings, real_mode=getattr(settings, "_real_mode", None) is True)


def legacy_buy_order():
    return PendingOrder(
        order_id="BUY-100.5",
        cycle_id="2025-01/2025-W02",
        candidate_key="STANDALONE_MONTHLY|XAUUSD:MONTHLY:2025-01:L0|BUY",
        kind="STANDALONE_MONTHLY",
        side="BUY",
        entry_price=100.5,
        stop_loss=94.5,
        take_profit=106.5,
        lot_size=0.01,
        reference_price=100.0,
    )


def sell_order():
    return PendingOrder(
        order_id="SELL-100.5",
        cycle_id="2025-01/2025-W02",
        candidate_key="STANDALONE_MONTHLY|XAUUSD:MONTHLY:2025-01:L0|SELL",
        kind="STANDALONE_MONTHLY",
        side="SELL",
        entry_price=100.5,
        stop_loss=106.5,
        take_profit=94.5,
        lot_size=0.01,
        reference_price=101.0,
    )


def test_buy_same_bar_tp_only_is_not_credited():
    """Conservative entry-candle policy: no entry-candle take profit.

    The M15 high may have happened before the fill, so the target is not
    credited in the entry candle; the next candle that reaches it is an
    ordinary, unambiguous take profit.
    """
    b = PaperBroker(make_settings_legacy())
    b.place_limit_order(legacy_buy_order())
    # Bid open 99.5 + spread 0.5 gives ask open 100.0, below the 100.5 BUY limit, so the
    # fill is a gap fill at the ask (min(limit, ask open) = 100.0), not at the 99.5 bid.
    # Bid high 107 >= 106.5 TP; bid low 99.3 > 94.5 SL.
    events = b.process_bar(candle(99.5, 107.0, 99.3, 106.0, 0))
    assert len(events.fills) == 1
    assert events.fills[0].gap is True
    assert events.fills[0].price == pytest.approx(100.0)
    assert events.exits == []
    assert b.entry_candle_tp_ignored == 1
    assert b.entry_candle_deferred == 1
    assert b.ambiguous_executions == 0

    later = b.process_bar(candle(106.0, 107.0, 105.5, 106.6, 1))
    trade = later.exits[0]
    assert trade.exit_reason == "TAKE_PROFIT"
    assert b.ambiguous_executions == 0
    assert trade.ambiguous is False, "single-touch later-bar TP must not be ambiguous"


def test_buy_same_bar_sl_only_is_not_ambiguous():
    b = PaperBroker(make_settings_legacy())
    b.place_limit_order(legacy_buy_order())
    # Open at 100.4 means the buy fills at 100.5; bid high 100.7 < 106.5 TP, bid low 93 <= 94.5 SL.
    events = b.process_bar(candle(100.4, 100.7, 93.0, 100.0, 0))
    trade = events.exits[0]
    assert trade.exit_reason == "STOP_LOSS"
    assert b.ambiguous_executions == 0
    assert trade.ambiguous is False, "single-touch same-bar SL must not be ambiguous"


def test_sell_same_bar_tp_only_is_not_credited():
    b = PaperBroker(make_settings_legacy())
    b.place_limit_order(sell_order())
    # Bid high 100.6 reaches the 100.5 limit while bid open 100.4 is below it, so the
    # sell fills at the limit without a gap; ask low 93.5 <= 94.5 TP, ask high 101.1 < 106.5 SL.
    events = b.process_bar(candle(100.4, 100.6, 93.0, 96.0, 0))
    assert len(events.fills) == 1
    assert events.fills[0].price == pytest.approx(100.5)
    assert events.fills[0].gap is False
    assert events.exits == []
    assert b.entry_candle_tp_ignored == 1
    assert b.ambiguous_executions == 0

    later = b.process_bar(candle(96.0, 96.2, 94.0, 94.2, 1))
    trade = later.exits[0]
    assert trade.exit_reason == "TAKE_PROFIT"
    assert b.ambiguous_executions == 0
    assert trade.ambiguous is False, "single-touch later-bar SELL TP must not be ambiguous"


def test_sell_same_bar_sl_only_is_not_ambiguous():
    b = PaperBroker(make_settings_legacy())
    b.place_limit_order(sell_order())
    # Ask high 107.5 touches the 106.5 stop; ask low 95.5 stays above the 94.5 target.
    events = b.process_bar(candle(100.4, 107.0, 95.0, 106.0, 0))
    trade = events.exits[0]
    assert trade.exit_reason == "STOP_LOSS"
    assert b.ambiguous_executions == 0
    assert trade.ambiguous is False, "single-touch same-bar SELL SL must not be ambiguous"


def test_genuine_double_touch_is_ambiguous():
    b = PaperBroker(make_settings_legacy())
    b.place_limit_order(legacy_buy_order())
    # Open at 105 is above the 106.5 target and the fill price is 105.0; the bar high 108 >= TP and low 93 <= SL.
    events = b.process_bar(candle(105.0, 108.0, 93.0, 100.0, 0))
    trade = events.exits[0]
    assert trade.exit_reason == "STOP_LOSS"
    assert trade.ambiguous is True
    assert b.ambiguous_executions == 1
    assert len(b.ambiguous_details) == 1
    assert b.ambiguous_details[0]["policy"] == "stop_first"


def test_sell_legitimate_gap_fill_increments_gap_fills():
    b = PaperBroker(make_settings_legacy())
    b.place_limit_order(sell_order())
    # Scenario 1: bid high 100.4 never reaches the 100.5 limit, so the SELL stays pending
    # and no gap fill can be charged.
    first = b.process_bar(candle(100.0, 100.4, 99.0, 99.5, 0))
    assert first.fills == []
    assert first.exits == []
    assert b.gap_fills == 0

    # Scenario 2: the bar opens at 108.0, above the 100.5 limit, so the SELL fills at the
    # open (max(limit, bid open) = 108.0) and is charged exactly one gap fill.
    b2 = PaperBroker(make_settings_legacy())
    b2.place_limit_order(sell_order())
    second = b2.process_bar(candle(108.0, 109.0, 107.0, 108.0, 0))
    assert len(second.fills) == 1
    assert second.fills[0].gap is True
    assert second.fills[0].price == pytest.approx(108.0)
    assert b2.gap_fills == 1, "legitimate gap fill of a pending SELL must increment gap_fills"
    # Ask high 109.5 also touches the 106.5 stop, so the same bar closes at the stop.
    assert len(second.exits) == 1
    assert second.exits[0].exit_reason == "STOP_LOSS"
    assert second.exits[0].exit_price == pytest.approx(106.5)


def test_legacy_single_price_data_emits_reconstruction_warning():
    settings = make_settings_legacy()
    settings_legacy = _attach_real_mode_flag(settings, None)

    warnings = _cost_warnings(settings_legacy)
    assert any("reconstructed" in w for w in warnings), (
        "legacy single-price data must warn about fixed-spread reconstruction"
    )


def test_bidask_data_does_not_emit_reconstruction_warning():
    settings = make_settings_bidask()
    settings_bidask = _attach_real_mode_flag(settings, True)
    warnings = _cost_warnings(settings_bidask)
    assert not any("reconstructed" in w for w in warnings), (
        "BidAsk data must not warn about fixed-spread reconstruction"
    )
    assert any("Historical Bid and Ask OHLC are used directly" in w for w in warnings), (
        "BidAsk data must emit the accurate historical-spread warning"
    )


def test_replication_of_backtest_bidask_warning_path():
    # April 2025 history (same price shape as helpers.backtest_candles) so that the
    # 2025-05-01 bar opens the first complete Monthly 2025-04 / Weekly 2025-W17 cycle.
    candles = [
        bid_ask_candle(150, 160, 140, 155, when=datetime(2025, 4, 1)),
        bid_ask_candle(155, 180, 150, 170, when=datetime(2025, 4, 2)),
        bid_ask_candle(170, 170, 100, 110, when=datetime(2025, 4, 3)),
        bid_ask_candle(110, 160, 140, 150, when=datetime(2025, 4, 4)),
        bid_ask_candle(150, 158, 140, 150, when=datetime(2025, 4, 7)),
        bid_ask_candle(150, 155, 145, 150, when=datetime(2025, 4, 8)),
        bid_ask_candle(150, 158, 140, 150, when=datetime(2025, 4, 14)),
        bid_ask_candle(150, 155, 145, 150, when=datetime(2025, 4, 15)),
        bid_ask_candle(140, 148, 140, 145, when=datetime(2025, 4, 21)),
        bid_ask_candle(145, 147, 131, 135, when=datetime(2025, 4, 22)),
        bid_ask_candle(135, 145, 135, 140, when=datetime(2025, 4, 23)),
        bid_ask_candle(140, 146, 138, 142, when=datetime(2025, 4, 24)),
        bid_ask_candle(142, 145, 140, 143, when=datetime(2025, 4, 25)),
        bid_ask_candle(143, 146, 132, 140, when=datetime(2025, 4, 28)),
        bid_ask_candle(140, 145, 133, 138, when=datetime(2025, 4, 29)),
        bid_ask_candle(138, 144, 134, 140, when=datetime(2025, 4, 30)),
        # Cycle bar: the 100.50 BUY limit fills intrabar at the ask low 99.30 and neither
        # bracket is reached (bid high 106 < 106.50, bid low 99 > 94.50).
        bid_ask_candle(105, 106, 99, 100, when=datetime(2025, 5, 1)),
        # Same month/week, so no cycle refresh; bid high 106 still misses the 106.50 target
        # and END_OF_DATA closes at the last bid close, 106.0.
        bid_ask_candle(103, 106, 102, 106, when=datetime(2025, 5, 2)),
    ]
    settings = make_settings_bidask()
    result = run_simulation(candles, settings)
    assert any("Historical Bid and Ask OHLC are used directly" in w for w in result.warnings)
    assert not any("reconstructed" in w for w in result.warnings)
    assert len(result.trades) == 1, "the fixture must produce exactly one closed trade"
    trade = result.trades[0]
    # Entry 100.5 (ask limit fill) and exit 106.0 (end-of-data bid close): 106.0 - 100.5.
    assert trade.entry_price == pytest.approx(100.5)
    assert trade.exit_reason == "END_OF_DATA"
    assert trade.exit_price == pytest.approx(106.0)
    assert trade.spread_cost == pytest.approx(0.0)
    assert trade.gross_pnl == pytest.approx(5.5)


if __name__ == "__main__":
    test_buy_same_bar_tp_only_is_not_ambiguous()
    test_buy_same_bar_sl_only_is_not_ambiguous()
    test_sell_same_bar_tp_only_is_not_ambiguous()
    test_sell_same_bar_sl_only_is_not_ambiguous()
    test_genuine_double_touch_is_ambiguous()
    test_sell_legitimate_gap_fill_increments_gap_fills()
    test_legacy_single_price_data_emits_reconstruction_warning()
    test_bidask_data_does_not_emit_reconstruction_warning()
    test_replication_of_backtest_bidask_warning_path()
    print("All narrow reproduction checks passed.")
