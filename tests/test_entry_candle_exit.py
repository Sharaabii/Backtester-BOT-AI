"""Conservative entry-candle exit policy.

M15 Bid/Ask OHLC cannot prove the chronological order of prices inside one bar.
A take profit touched in the candle that opened a position may have happened
*before* the fill, so it is never credited there.  An adverse stop is assumed to
happen after the fill, which can only make the outcome worse.
"""

from __future__ import annotations

from datetime import datetime, timedelta

import pytest

from helpers import make_settings
from xauusd_bot.broker import PaperBroker
from xauusd_bot.market_data import BidAskCandle, Candle
from xauusd_bot.orders import PendingOrder

T0 = datetime(2025, 1, 6, 0, 0)
STEP = timedelta(minutes=15)


def bar(open_, high, low, close, index=0, spread=0.0):
    return Candle(
        T0 + index * STEP,
        open_,
        high + spread if spread else high,
        low,
        close,
    )


def bid_ask_bar(open_, high, low, close, index=0, spread=0.30):
    return BidAskCandle(
        open_time=T0 + index * STEP,
        bid_open=open_,
        bid_high=high,
        bid_low=low,
        bid_close=close,
        ask_open=open_ + spread,
        ask_high=high + spread,
        ask_low=low + spread,
        ask_close=close + spread,
        spread_close=spread,
    )


def order(side="BUY"):
    if side == "BUY":
        entry, stop, target = 100.5, 94.5, 106.5
    else:
        entry, stop, target = 100.5, 106.5, 94.5
    return PendingOrder(
        order_id=f"{side}-100.5",
        cycle_id="2025-01/2025-W02",
        candidate_key=f"STANDALONE_MONTHLY|XAUUSD:MONTHLY:2025-01:L0|{side}",
        kind="STANDALONE_MONTHLY",
        side=side,
        entry_price=entry,
        stop_loss=stop,
        take_profit=target,
        lot_size=0.01,
        reference_price=100.0 if side == "BUY" else 101.0,
    )


def broker(**kwargs):
    return PaperBroker(make_settings(**kwargs))


# -- 22-24: BUY --------------------------------------------------------------


def test_buy_entry_candle_tp_only_is_never_credited():
    b = broker()
    b.place_limit_order(order("BUY"))

    events = b.process_bar(bar(100.5, 107.0, 100.4, 106.0))

    assert len(events.fills) == 1
    assert events.exits == []
    assert b.entry_candle_tp_ignored == 1
    assert b.entry_candle_sl_exits == 0
    assert b.entry_candle_deferred == 1
    assert b.ambiguous_executions == 0
    assert len(b.open_positions()) == 1, "the position must stay open"


def test_buy_entry_candle_stop_is_taken_conservatively():
    b = broker()
    b.place_limit_order(order("BUY"))

    events = b.process_bar(bar(100.5, 100.6, 94.0, 95.0))

    assert len(events.exits) == 1
    trade = events.exits[0]
    assert trade.exit_reason == "STOP_LOSS"
    assert trade.exit_price == pytest.approx(94.5)
    assert trade.entry_candle_exit is True
    assert trade.ambiguous is False
    assert b.entry_candle_sl_exits == 1
    assert b.entry_candle_tp_ignored == 0


def test_buy_entry_candle_both_brackets_stop_wins():
    b = broker()
    b.place_limit_order(order("BUY"))

    events = b.process_bar(bar(100.5, 108.0, 94.0, 100.0))

    trade = events.exits[0]
    assert trade.exit_reason == "STOP_LOSS"
    assert trade.exit_price == pytest.approx(94.5)
    assert trade.entry_candle_exit is True
    assert trade.ambiguous is True
    assert b.ambiguous_executions == 1
    assert b.entry_candle_tp_ignored == 0


# -- 25-27: SELL -------------------------------------------------------------


def test_sell_entry_candle_tp_only_is_never_credited():
    b = broker()
    b.place_limit_order(order("SELL"))

    events = b.process_bar(bar(100.5, 100.5, 94.0, 95.0))

    assert len(events.fills) == 1
    assert events.exits == []
    assert b.entry_candle_tp_ignored == 1
    assert b.entry_candle_deferred == 1
    assert b.ambiguous_executions == 0


def test_sell_entry_candle_stop_is_taken_conservatively():
    b = broker()
    b.place_limit_order(order("SELL"))

    events = b.process_bar(bar(100.5, 107.0, 95.0, 106.0))

    trade = events.exits[0]
    assert trade.exit_reason == "STOP_LOSS"
    assert trade.exit_price == pytest.approx(106.5)
    assert trade.entry_candle_exit is True
    assert trade.ambiguous is False


def test_sell_entry_candle_both_brackets_stop_wins():
    b = broker()
    b.place_limit_order(order("SELL"))

    events = b.process_bar(bar(100.5, 107.0, 94.0, 100.0))

    trade = events.exits[0]
    assert trade.exit_reason == "STOP_LOSS"
    assert trade.ambiguous is True
    assert b.ambiguous_executions == 1


# -- 28: previously existing positions keep the original behaviour -----------


def test_position_from_an_earlier_candle_keeps_stop_first_and_credits_tp():
    b = broker()
    b.place_limit_order(order("BUY"))
    b.process_bar(bar(100.5, 100.6, 100.4, 100.5, 0))  # fills, nothing touched

    touched_target = b.process_bar(bar(100.5, 107.0, 100.4, 106.0, 1))
    assert touched_target.exits[0].exit_reason == "TAKE_PROFIT"
    assert touched_target.exits[0].entry_candle_exit is False

    other = broker()
    other.place_limit_order(order("BUY"))
    other.process_bar(bar(100.5, 100.6, 100.4, 100.5, 0))
    both = other.process_bar(bar(100.5, 108.0, 94.0, 100.0, 1))
    assert both.exits[0].exit_reason == "STOP_LOSS"
    assert both.exits[0].ambiguous is True


# -- 29: gap and quote rules ------------------------------------------------


def test_entry_candle_stop_does_not_use_the_bar_open():
    """The open precedes the fill, so a fresh position exits at its stop price."""
    b = broker()
    b.place_limit_order(order("BUY"))

    events = b.process_bar(bar(101.0, 101.2, 90.0, 91.0))

    trade = events.exits[0]
    assert trade.entry_price == pytest.approx(100.5)
    assert trade.exit_reason == "STOP_LOSS"
    assert trade.exit_price == pytest.approx(94.5), "not the 101.0 open"
    assert trade.entry_candle_exit is True


def test_gap_execution_for_a_pre_existing_position_is_unchanged():
    b = broker()
    b.place_limit_order(order("BUY"))
    b.process_bar(bar(100.5, 100.6, 100.4, 100.5, 0))

    events = b.process_bar(bar(90.0, 91.0, 88.0, 89.0, 1))

    assert events.exits[0].exit_reason == "STOP_LOSS"
    assert events.exits[0].exit_price == pytest.approx(90.0)


# -- 30: Bid/Ask quoting and the spread -------------------------------------


def test_entry_candle_stop_on_bid_ask_data_never_charges_a_second_spread():
    b = broker(costs={"spread_price": 0.30})
    b.place_limit_order(order("BUY"))

    # Ask low 100.20 + 0.30 = 100.50 fills the limit; bid low 94.0 stops it out.
    events = b.process_bar(bid_ask_bar(101.0, 101.5, 94.0, 95.0))

    trade = events.exits[0]
    assert trade.exit_reason == "STOP_LOSS"
    assert trade.spread_cost == 0.0
    assert trade.entry_candle_exit is True


def test_sell_entry_candle_uses_the_ask_high_for_its_stop():
    b = broker(costs={"spread_price": 0.30})
    b.place_limit_order(order("SELL"))

    # Bid high 106.4 reaches the 100.5 limit intrabar (the open is below it) and
    # ask high 106.7 crosses the 106.5 stop; both are checked on the right quote.
    events = b.process_bar(bid_ask_bar(100.0, 106.4, 95.0, 100.4))

    trade = events.exits[0]
    assert trade.exit_reason == "STOP_LOSS"
    assert trade.spread_cost == 0.0


# -- metrics ----------------------------------------------------------------


def test_result_metrics_report_the_entry_candle_accounting():
    from helpers import backtest_candles
    from xauusd_bot.backtest import run_simulation

    metrics = run_simulation(backtest_candles(), make_settings()).metrics
    assert metrics["entry_candle_policy"] == "conservative_no_entry_candle_tp"
    same_bar = metrics["same_bar"]
    assert set(same_bar) == {
        "entry_candle_closes",
        "entry_candle_sl_exits",
        "tp_touches_not_credited",
        "positions_deferred_to_next_candle",
        "later_candle_exits",
    }
    assert same_bar["later_candle_exits"] >= 0
    assert same_bar["positions_deferred_to_next_candle"] >= 0
