"""Execution-model tests: quote reconstruction, gaps, bracket sequencing, costs."""

from __future__ import annotations

from datetime import datetime, timedelta

import pytest

from helpers import make_settings
from xauusd_bot.broker import BrokerError, CancelOutcome, ExitPriceBasis, PaperBroker
from xauusd_bot.market_data import BidAskCandle, Candle
from xauusd_bot.orders import PendingOrder

T0 = datetime(2025, 1, 6, 0, 0)
STEP = timedelta(minutes=5)


def bar(o, h, l, c, index=0):
    return Candle(T0 + index * STEP, o, h, l, c)


def bidask_bar(o, h, l, c, index=0, spread=0.30):
    return BidAskCandle(
        T0 + index * STEP,
        o,
        h,
        l,
        c,
        o + spread,
        h + spread,
        l + spread,
        c + spread,
        spread_close=spread,
    )


def order(side="BUY", entry=100.5, sl=94.5, tp=106.5, lot=0.01):
    return PendingOrder(
        order_id=f"{side}-{entry}",
        cycle_id="2025-01/2025-W02",
        candidate_key=f"STANDALONE_MONTHLY|XAUUSD:MONTHLY:2025-01:L0|{side}",
        kind="STANDALONE_MONTHLY",
        side=side,
        entry_price=entry,
        stop_loss=sl,
        take_profit=tp,
        lot_size=lot,
        reference_price=round(entry - 0.5, 2) if side == "BUY" else round(entry + 0.5, 2),
    )


def broker(**kwargs):
    return PaperBroker(make_settings(**kwargs))


def test_buy_limit_needs_the_ask_and_fills_at_the_limit():
    b = broker(costs={"spread_price": 0.3})
    b.place_limit_order(order("BUY"))

    # bid low 100.30 -> ask low 100.60: not touched.
    events = b.process_bar(bar(105, 105.5, 100.3, 100.4, 0))
    assert events.fills == []

    # bid low 100.20 -> ask low 100.50: filled at the limit, not at the open.
    events = b.process_bar(bar(100.4, 100.6, 100.2, 100.5, 1))
    assert len(events.fills) == 1
    assert events.fills[0].price == pytest.approx(100.5)
    assert events.fills[0].gap is False


def test_ask_series_reconstructs_the_bid():
    b = broker(
        costs={"spread_price": 0.3},
        backtest={"input_price_series": "ask"},
    )
    b.place_limit_order(order("SELL", entry=100.5, sl=106.5, tp=94.5))

    # ask high 100.70 -> bid high 100.40: not touched.
    assert b.process_bar(bar(100, 100.7, 99, 100.4, 0)).fills == []

    # ask high 100.90 -> bid high 100.60: filled.
    events = b.process_bar(bar(100, 100.9, 99, 100.4, 1))
    assert len(events.fills) == 1
    assert events.fills[0].price == pytest.approx(100.5)
    assert b.gap_fills == 0


def test_gap_through_a_buy_limit_fills_at_the_better_open():
    b = broker()
    b.place_limit_order(order("BUY"))
    events = b.process_bar(bar(99.0, 99.5, 98.0, 99.2, 0))

    assert events.fills[0].price == pytest.approx(99.0)
    assert events.fills[0].gap is True
    assert b.gap_fills == 1


def test_gap_through_a_buy_stop_fills_at_the_open_not_the_stop():
    b = broker()
    b.place_limit_order(order("BUY"))
    b.process_bar(bar(100.4, 100.6, 100.2, 100.5, 0))
    events = b.process_bar(bar(90.0, 91.0, 88.0, 89.0, 1))

    assert len(events.exits) == 1
    assert events.exits[0].exit_reason == "STOP_LOSS"
    assert events.exits[0].exit_price == pytest.approx(90.0)
    assert events.exits[0].ambiguous is False


def test_gap_through_a_take_profit_fills_at_the_better_open():
    b = broker()
    b.place_limit_order(order("BUY"))
    b.process_bar(bar(100.4, 100.6, 100.2, 100.5, 0))
    events = b.process_bar(bar(110.0, 111.0, 109.0, 110.5, 1))

    assert events.exits[0].exit_reason == "TAKE_PROFIT"
    assert events.exits[0].exit_price == pytest.approx(110.0)
    assert events.exits[0].ambiguous is False


def test_long_exit_uses_the_bid():
    b = broker(costs={"spread_price": 0.3})
    b.place_limit_order(order("BUY"))
    b.process_bar(bar(100.4, 100.6, 100.2, 100.5, 0))
    events = b.process_bar(bar(105, 107.0, 104.0, 106.0, 1))

    trade = events.exits[0]
    assert trade.exit_reason == "TAKE_PROFIT"
    assert trade.exit_price == pytest.approx(106.5)  # bid bracket price
    # Gross is mid-to-mid: 6.00 realised plus the 0.30 spread, then deducted.
    assert trade.gross_pnl == pytest.approx(6.3)
    assert trade.spread_cost == pytest.approx(0.3)
    assert trade.net_pnl == pytest.approx(6.0)
    assert trade.ambiguous is False


def test_short_stop_uses_the_ask():
    b = broker(costs={"spread_price": 0.3})
    b.place_limit_order(order("SELL", entry=100.5, sl=106.5, tp=94.5))
    b.process_bar(bar(100.0, 100.6, 99.0, 100.4, 0))
    # ask high = 106.30 + 0.30 = 106.60 >= 106.50
    events = b.process_bar(bar(100.0, 106.3, 99.0, 105.0, 1))

    trade = events.exits[0]
    assert trade.exit_reason == "STOP_LOSS"
    assert trade.exit_price == pytest.approx(106.5)
    assert trade.net_pnl == pytest.approx(-6.0)
    assert trade.ambiguous is False


def test_sell_position_evaluated_without_a_gap_does_not_charge_gap_fills():
    # SELL brackets are inverted relative to a BUY: stop above and target below entry.
    b = broker()
    b.place_limit_order(order("SELL", sl=106.5, tp=94.5))
    assert b.gap_fills == 0
    # bid high 100.60 >= 100.50 fills at the limit without a gap (bid open 100.00 is
    # below the limit); ask high 100.60 < 106.50 and ask low 99.00 > 94.50, so the
    # position is still open after the fill bar.
    events = b.process_bar(bar(100.0, 100.6, 99.0, 100.4, 0))
    assert len(events.fills) == 1
    assert events.fills[0].price == pytest.approx(100.5)
    assert events.fills[0].gap is False
    assert events.exits == []
    assert b.gap_fills == 0


def test_single_bar_with_both_brackets_is_conservative_and_counted():
    b = broker()
    b.place_limit_order(order("BUY"))
    events = b.process_bar(bar(105.0, 108.0, 93.0, 100.0, 0))

    assert len(events.exits) == 1
    trade = events.exits[0]
    assert trade.exit_reason == "STOP_LOSS"
    assert trade.exit_price == pytest.approx(94.5)
    assert trade.ambiguous is True
    assert b.ambiguous_executions == 1
    assert b.ambiguous_details[0]["policy"] == "stop_first"
    assert b.gap_fills == 0


def test_take_profit_is_not_credited_inside_the_entry_candle():
    """Conservative entry-candle policy.

    The entry candle's high may precede the fill, so the target is never
    credited in that candle.  A later candle that reaches it is an ordinary,
    unambiguous take profit.
    """
    b = broker()
    b.place_limit_order(order("BUY"))
    events = b.process_bar(bar(100.4, 107.0, 100.3, 106.0, 0))

    assert len(events.fills) == 1
    assert events.exits == []
    assert b.entry_candle_tp_ignored == 1
    assert b.entry_candle_deferred == 1
    assert b.ambiguous_executions == 0

    later = b.process_bar(bar(106.0, 107.0, 105.5, 106.6, 1))
    assert later.exits[0].exit_reason == "TAKE_PROFIT"
    assert b.ambiguous_executions == 0
    assert later.exits[0].ambiguous is False


def test_stop_loss_is_not_ambiguous_when_only_the_stop_is_hit():
    b = broker()
    b.place_limit_order(order("BUY"))
    events = b.process_bar(bar(100.4, 100.7, 93.0, 100.0, 0))

    assert events.exits[0].exit_reason == "STOP_LOSS"
    assert b.ambiguous_executions == 0
    assert events.exits[0].ambiguous is False


def test_ambiguous_is_false_for_a_same_bar_sapture_stop_only():
    b = broker()
    b.place_limit_order(order("BUY"))
    # Same bar as the fill, but only the stop is touched.
    events = b.process_bar(bar(105.0, 100.5, 93.0, 100.0, 0))

    assert len(events.exits) == 1
    assert events.exits[0].exit_reason == "STOP_LOSS"
    assert b.ambiguous_executions == 0
    assert events.exits[0].ambiguous is False


def test_slippage_applies_to_the_stop_but_not_the_target():
    stop_broker = broker(costs={"slippage_price": 0.2})
    stop_broker.place_limit_order(order("BUY"))
    # Open above the limit so the fill is the limit price, not a gap fill.
    stop_broker.process_bar(bar(100.6, 100.7, 100.2, 100.5, 0))
    stop = stop_broker.process_bar(bar(100, 100.5, 93, 95, 1)).exits[0]
    assert stop.exit_price == pytest.approx(94.3)
    assert stop.slippage_cost == pytest.approx(0.2)
    assert stop.net_pnl == pytest.approx(-6.2)
    assert stop.ambiguous is False

    target_broker = broker(costs={"slippage_price": 0.2})
    target_broker.place_limit_order(order("BUY"))
    target_broker.process_bar(bar(100.6, 100.7, 100.2, 100.5, 0))
    target = target_broker.process_bar(bar(105, 107, 104, 106, 1)).exits[0]
    assert target.exit_price == pytest.approx(106.5)
    assert target.slippage_cost == pytest.approx(0.0)
    assert target.ambiguous is False


def test_commission_is_charged_per_lot():
    b = broker(costs={"commission_per_lot": 7.0})
    b.place_limit_order(order("BUY"))
    b.process_bar(bar(100.6, 100.7, 100.2, 100.5, 0))
    trade = b.process_bar(bar(105, 107, 104, 106, 1)).exits[0]

    assert trade.commission == pytest.approx(0.07)  # 7.00 * 0.01 lot
    assert trade.net_pnl == pytest.approx(6.0 - 0.07)
    assert trade.ambiguous is False


def test_costs_bridge_reconciles_for_every_trade():
    b = broker(costs={"spread_price": 0.3, "commission_per_lot": 7.0})
    b.place_limit_order(order("BUY"))
    b.process_bar(bar(100.6, 100.7, 100.2, 100.5, 0))
    trade = b.process_bar(bar(105, 107, 104, 106, 1)).exits[0]

    assert trade.costs == pytest.approx(
        trade.spread_cost + trade.commission + trade.slippage_cost + trade.swap_cost
    )
    assert trade.net_pnl == pytest.approx(trade.gross_pnl - trade.costs)
    assert b.balance == pytest.approx(10_000 + trade.net_pnl)


def test_open_position_cap_is_never_exceeded():
    b = broker(orders={"max_open_positions": 2}, costs={"spread_price": 0.0})
    for entry in (100.5, 99.5, 98.5):
        b.place_limit_order(order("BUY", entry=entry, sl=entry - 6, tp=entry + 6))

    events = b.process_bar(bar(101, 101.5, 98.0, 100.0, 0))
    assert len(events.fills) == 2
    assert b.size() == 2
    assert len(b.pending_orders()) == 1
    assert b.gap_fills == 0


def test_cancelling_a_pending_order_does_not_open_a_position():
    b = broker()
    b.place_limit_order(order("BUY"))
    b.cancel_order("BUY-100.5")
    events = b.process_bar(bar(100, 101, 99, 100, 0))

    assert events.fills == []
    assert b.size() == 0
    assert b.cancellations == 1
    assert b.gap_fills == 0


def test_position_filled_on_a_bar_is_only_bracketed_intrabar():
    b = broker()
    b.place_limit_order(order("BUY"))
    # The open (105) is above the target, but the fill happens later in the
    # bar. Using the open would wrongly book a take profit.
    events = b.process_bar(bar(105.0, 106.0, 100.2, 101.0, 0))

    assert len(events.fills) == 1
    assert events.exits == []
    assert b.gap_fills == 0
    assert b.ambiguous_executions == 0


# -- B-1: an explicit exit quote for refresh and end-of-data -----------------


def test_refresh_buy_exits_at_the_bid_open_not_the_bid_close():
    b = broker(costs={"spread_price": 0.5})
    b.place_limit_order(order("BUY"))
    assert b.process_bar(bidask_bar(100.4, 100.6, 100.2, 100.5, 0)).fills[0].price == (
        pytest.approx(100.5)
    )

    exit_bar = bidask_bar(105.0, 107.0, 104.0, 106.0, 1)
    trade = b.close_position(
        "BUY-100.5",
        exit_bar.bid_open,
        exit_bar.open_time,
        "CYCLE_REFRESH",
        candle=exit_bar,
        price_basis=ExitPriceBasis.OPEN,
    )

    assert trade.exit_price == pytest.approx(105.0)  # bid open, not bid close
    assert trade.exit_price != pytest.approx(106.0)
    assert trade.spread_cost == 0.0  # real quotes already contain the spread
    assert trade.gross_pnl == pytest.approx(4.5)
    assert trade.net_pnl == pytest.approx(4.5)


def test_refresh_sell_exits_at_the_ask_open_not_the_ask_close():
    b = broker(costs={"spread_price": 0.5})
    b.place_limit_order(order("SELL", sl=106.5, tp=94.5))
    assert b.process_bar(bidask_bar(100.0, 100.6, 99.0, 100.4, 0)).fills[0].price == (
        pytest.approx(100.5)
    )

    exit_bar = bidask_bar(102.0, 104.0, 101.0, 103.5, 1)
    trade = b.close_position(
        "SELL-100.5",
        exit_bar.bid_open,
        exit_bar.open_time,
        "CYCLE_REFRESH",
        candle=exit_bar,
        price_basis=ExitPriceBasis.OPEN,
    )

    assert trade.exit_price == pytest.approx(102.3)  # ask open, not ask close
    assert trade.exit_price != pytest.approx(103.8)
    assert trade.spread_cost == 0.0
    assert trade.gross_pnl == pytest.approx(-1.8)
    assert trade.net_pnl == pytest.approx(-1.8)


def test_end_of_data_exits_at_the_close_quote_not_the_open():
    b = broker(costs={"spread_price": 0.5})
    b.place_limit_order(order("BUY"))
    b.process_bar(bidask_bar(100.4, 100.6, 100.2, 100.5, 0))

    last = bidask_bar(103.0, 104.0, 102.0, 103.5, 1)
    trades = b.close_all(last.bid_close, last.open_time, "END_OF_DATA", candle=last)

    assert trades[0].exit_reason == "END_OF_DATA"
    assert trades[0].exit_price == pytest.approx(103.5)  # bid close, not open
    assert trades[0].spread_cost == 0.0


def test_refresh_matches_the_legacy_single_price_path():
    b = broker(costs={"spread_price": 0.5})
    b.place_limit_order(order("BUY"))
    b.process_bar(bar(100.6, 100.7, 99.9, 100.5, 0))

    exit_bar = bar(105.0, 107.0, 104.0, 106.0, 1)
    trade = b.close_position(
        "BUY-100.5",
        exit_bar.open,
        exit_bar.open_time,
        "CYCLE_REFRESH",
        candle=exit_bar,
        price_basis=ExitPriceBasis.OPEN,
    )

    assert trade.exit_price == pytest.approx(105.0)  # bid series: the open is the bid
    assert trade.spread_cost == pytest.approx(0.5)
    assert trade.gross_pnl == pytest.approx(5.0)  # mid-to-mid: 4.50 + 0.50
    assert trade.net_pnl == pytest.approx(4.5)


# -- B-2: only a strict pass through the limit is a gap ---------------------- 


def test_buy_limit_traded_exactly_at_the_limit_is_not_a_gap():
    b = broker()
    b.place_limit_order(order("BUY"))
    events = b.process_bar(bar(100.5, 100.8, 99.9, 100.2, 0))

    assert len(events.fills) == 1
    assert events.fills[0].price == pytest.approx(100.5)
    assert events.fills[0].gap is False
    assert b.gap_fills == 0


def test_sell_limit_traded_exactly_at_the_limit_is_not_a_gap():
    b = broker()
    b.place_limit_order(order("SELL", sl=106.5, tp=94.5))
    events = b.process_bar(bar(100.5, 100.8, 99.9, 100.2, 0))

    assert len(events.fills) == 1
    assert events.fills[0].price == pytest.approx(100.5)
    assert events.fills[0].gap is False
    assert b.gap_fills == 0


def test_buy_limit_gapped_at_the_open_counts_one_gap_fill():
    b = broker()
    b.place_limit_order(order("BUY"))
    events = b.process_bar(bar(100.2, 100.6, 99.5, 100.0, 0))

    assert len(events.fills) == 1
    assert events.fills[0].price == pytest.approx(100.2)  # ask open, better than limit
    assert events.fills[0].gap is True
    assert b.gap_fills == 1


def test_sell_limit_gapped_at_the_open_counts_one_gap_fill():
    b = broker()
    b.place_limit_order(order("SELL", sl=106.5, tp=94.5))
    events = b.process_bar(bar(101.0, 102.0, 100.0, 101.5, 0))

    assert len(events.fills) == 1
    assert events.fills[0].price == pytest.approx(101.0)  # bid open, better than limit
    assert events.fills[0].gap is True
    assert b.gap_fills == 1


def test_normal_limit_fills_are_not_classified_as_gaps():
    buy = broker()
    buy.place_limit_order(order("BUY"))
    assert buy.process_bar(bar(100.8, 101.0, 100.4, 100.6, 0)).fills[0].gap is False
    assert buy.gap_fills == 0

    sell = broker()
    sell.place_limit_order(order("SELL", sl=106.5, tp=94.5))
    assert sell.process_bar(bar(100.0, 100.6, 99.4, 99.8, 0)).fills[0].gap is False
    assert sell.gap_fills == 0


# -- B-3: BidAsk quotes, spread accounting and mixed data --------------------


def test_bidask_buy_uses_real_quotes_without_a_second_spread():
    b = broker(costs={"spread_price": 0.5, "commission_per_lot": 7.0})
    b.place_limit_order(order("BUY"))
    b.process_bar(bidask_bar(100.4, 100.6, 100.2, 100.5, 0))

    trade = b.process_bar(bidask_bar(105.0, 107.0, 104.0, 106.0, 1)).exits[0]

    assert trade.exit_reason == "TAKE_PROFIT"
    assert trade.exit_price == pytest.approx(106.5)
    assert trade.spread_cost == 0.0
    assert trade.gross_pnl == pytest.approx(6.0)
    assert trade.costs == pytest.approx(0.07)
    assert trade.net_pnl == pytest.approx(5.93)


def test_bidask_sell_uses_real_quotes_without_a_second_spread():
    b = broker(costs={"spread_price": 0.5})
    b.place_limit_order(order("SELL", sl=106.5, tp=94.5))
    b.process_bar(bidask_bar(100.0, 100.6, 99.0, 100.4, 0))

    # ask high = 106.30 + 0.30 = 106.60 >= 106.50
    trade = b.process_bar(bidask_bar(100.0, 106.3, 99.0, 105.0, 1)).exits[0]

    assert trade.exit_reason == "STOP_LOSS"
    assert trade.exit_price == pytest.approx(106.5)
    assert trade.spread_cost == 0.0
    assert trade.gross_pnl == pytest.approx(-6.0)
    assert trade.net_pnl == pytest.approx(-6.0)


def test_legacy_close_without_a_candle_keeps_the_fixed_spread_path():
    b = broker(costs={"spread_price": 0.5})
    b.place_limit_order(order("BUY"))
    b.process_bar(bar(100.6, 100.7, 99.9, 100.5, 0))

    trade = b.close_position("BUY-100.5", 106.0, T0 + STEP, "CYCLE_REFRESH")

    assert trade.exit_price == pytest.approx(106.0)  # bid series: the price is the bid
    assert trade.spread_cost == pytest.approx(0.5)
    assert trade.gross_pnl == pytest.approx(6.0)  # mid-to-mid: 5.50 + 0.50
    assert trade.net_pnl == pytest.approx(5.5)


def test_bidask_close_without_the_bar_is_rejected():
    b = broker(costs={"spread_price": 0.5})
    b.place_limit_order(order("BUY"))
    b.process_bar(bidask_bar(100.4, 100.6, 100.2, 100.5, 0))

    with pytest.raises(BrokerError, match="Bid/Ask quotes"):
        b.close_position("BUY-100.5", 106.0, T0 + STEP, "CYCLE_REFRESH")

    assert b.size() == 1  # the position is not silently closed at a fabricated price


def test_mixed_single_price_and_bidask_bars_are_rejected():
    single_first = broker()
    single_first.process_bar(bar(100, 101, 99, 100.5, 0))
    with pytest.raises(BrokerError, match="mixed"):
        single_first.process_bar(bidask_bar(100, 101, 99, 100.5, 1))

    bidask_first = broker()
    bidask_first.process_bar(bidask_bar(100, 101, 99, 100.5, 0))
    with pytest.raises(BrokerError, match="mixed"):
        bidask_first.process_bar(bar(100, 101, 99, 100.5, 1))


# -- B-4: ambiguous means a real double touch on that bar --------------------


def test_next_bar_target_only_is_not_ambiguous():
    b = broker()
    b.place_limit_order(order("BUY"))
    b.process_bar(bar(100.4, 100.6, 100.2, 100.5, 0))

    trade = b.process_bar(bar(105.0, 107.0, 104.0, 106.0, 1)).exits[0]

    assert trade.exit_reason == "TAKE_PROFIT"
    assert trade.ambiguous is False
    assert b.ambiguous_executions == 0


def test_next_bar_stop_only_is_not_ambiguous():
    b = broker()
    b.place_limit_order(order("BUY"))
    b.process_bar(bar(100.4, 100.6, 100.2, 100.5, 0))

    trade = b.process_bar(bar(100.0, 100.2, 93.0, 95.0, 1)).exits[0]

    assert trade.exit_reason == "STOP_LOSS"
    assert trade.ambiguous is False
    assert b.ambiguous_executions == 0


def test_next_bar_double_touch_is_ambiguous_and_counted_once():
    b = broker()
    b.place_limit_order(order("BUY"))
    b.process_bar(bar(100.4, 100.6, 100.2, 100.5, 0))

    trade = b.process_bar(bar(103.0, 108.0, 93.0, 100.0, 1)).exits[0]

    assert trade.exit_reason == "STOP_LOSS"  # stop_first still decides
    assert trade.exit_price == pytest.approx(94.5)
    assert trade.ambiguous is True
    assert b.ambiguous_executions == 1
    assert len(b.ambiguous_details) == 1
    assert b.ambiguous_details[0]["time"] == (T0 + STEP).isoformat(sep=" ")


# -- permanent cancel-contract coverage ---------------------------------------


def test_cancel_order_reports_cancelled_then_already_terminal():
    b = broker()
    b.place_limit_order(order("BUY"))
    assert b.is_pending("BUY-100.5") is True
    assert b.cancel_order("BUY-100.5") is CancelOutcome.CANCELLED
    assert b.is_pending("BUY-100.5") is False
    # A second cancel is provably terminal, not a failure.
    assert b.cancel_order("BUY-100.5") is CancelOutcome.ALREADY_TERMINAL
    assert b.cancellations == 1


def test_cancel_order_after_a_fill_is_already_terminal():
    b = broker()
    b.place_limit_order(order("BUY"))
    b.process_bar(bar(100.4, 100.6, 100.2, 100.5, 0))
    assert b.is_pending("BUY-100.5") is False
    assert b.cancel_order("BUY-100.5") is CancelOutcome.ALREADY_TERMINAL


def test_cancel_order_of_an_unknown_id_is_unknown():
    assert broker().cancel_order("never-placed") is CancelOutcome.UNKNOWN
