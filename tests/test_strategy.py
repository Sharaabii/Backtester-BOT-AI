from __future__ import annotations

from datetime import datetime

import pytest

from helpers import (
    MARKET,
    far_weekly,
    make_settings,
    near_weekly,
    standard_monthly,
)
from xauusd_bot.confluence import CandidateKind
from xauusd_bot.config import ConfigError
from xauusd_bot.orders import PendingOrder
from xauusd_bot.reasons import ReasonCode
from xauusd_bot.state import BotState, OpenPosition
from xauusd_bot.strategy import Strategy, cycle_identity

AS_OF = datetime(2025, 2, 3)
MONTHLY = standard_monthly()
WEEKLY = near_weekly()


def evaluate(
    settings,
    state: BotState | None = None,
    weekly=None,
    monthly=None,
    market_price: float | None = MARKET,
):
    state = state if state is not None else BotState(instrument="XAUUSD")
    result = Strategy(settings).evaluate_levels(
        monthly or MONTHLY, weekly or WEEKLY, AS_OF, state, market_price=market_price
    )
    return result, state


def make_pending(order_id: str = "old-order") -> PendingOrder:
    return PendingOrder(
        order_id=order_id,
        cycle_id="2024-12/2024-W52",
        candidate_key="STANDALONE_MONTHLY|XAUUSD:MONTHLY:2024-12:L0",
        kind="STANDALONE_MONTHLY",
        side="BUY",
        entry_price=100.5,
        stop_loss=94.5,
        take_profit=106.5,
        lot_size=0.01,
        reference_price=100.0,
    )


def make_position(ticket: str = "T1") -> OpenPosition:
    return OpenPosition(
        ticket=ticket,
        order_id="old-order",
        candidate_key="STANDALONE_MONTHLY|XAUUSD:MONTHLY:2024-12:L0",
        side="BUY",
        entry_price=100.5,
        stop_loss=94.5,
        take_profit=106.5,
        lot_size=0.01,
        opened_at="2025-01-02 00:00:00",
    )


def test_cycle_identity_uses_both_periods():
    assert cycle_identity(MONTHLY, WEEKLY) == "2025-01/2025-W04"
    other_week = near_weekly("2025-W05")
    assert cycle_identity(MONTHLY, other_week) == "2025-01/2025-W05"


def test_resolved_settings_produce_market_relative_orders_with_offsets():
    settings = make_settings(
        strategy={"order_sides": ("BUY", "SELL")}, orders={"max_pending_orders": 4}
    )
    result, _ = evaluate(settings)

    assert result.blocked_reasons == ()
    assert result.order_plan is not None
    orders = result.order_plan.orders
            # Market 105: the 100.20 confluence is below it (BUY 100.70); Monthly
        # 110 and 120 are the two nearest levels above it (SELL 109.50, 119.50).
    assert len(orders) == 3

    confluence = [order for order in orders if order.kind == "CONFLUENCE"]
    assert len(confluence) == 1
    buy = confluence[0]
    assert buy.side == "BUY"
    assert buy.entry_price == pytest.approx(100.7)  # highest line 100.2 + 0.50
    assert buy.stop_loss == pytest.approx(94.7)
    assert buy.take_profit == pytest.approx(106.7)

    sells = sorted(
        order.entry_price for order in orders if order.side == "SELL"
    )
    assert sells == pytest.approx([109.5, 119.5])


def test_single_candidate_never_produces_both_sides():
    settings = make_settings(
        strategy={"order_sides": ("BUY", "SELL")}, orders={"max_pending_orders": 4}
    )
    result, _ = evaluate(settings)
    keys = [order.candidate_key for order in result.order_plan.orders]
    assert len(keys) == len(set(keys))


def test_missing_reference_blocks_confluence_orders_only():
    settings = make_settings(
        strategy={"confluence_entry_reference": None, "order_sides": ("BUY", "SELL")}
    )
    result, _ = evaluate(settings)

    confluence = [
        evaluation
        for evaluation in result.evaluations
        if evaluation.candidate.kind is CandidateKind.CONFLUENCE
    ]
    assert confluence and any(item.eligible for item in confluence)
    assert result.order_plan is not None


def test_missing_tolerance_blocks_everything_but_cycle_still_reported():
    settings = make_settings(strategy={"confluence_tolerance_pips": None})
    result, _ = evaluate(settings)

    assert ReasonCode.CONFLUENCE_TOLERANCE_UNDEFINED in result.blocked_reasons
    assert result.evaluations == ()
    assert result.order_plan is None
    assert result.monthly is not None and result.weekly is not None


def test_missing_market_price_blocks_order_submission():
    settings = make_settings(strategy={"order_sides": ("BUY", "SELL")})
    result, _ = evaluate(settings, market_price=None)

    assert result.order_plan is not None
    assert result.order_plan.orders == ()
    assert ReasonCode.MARKET_PRICE_UNAVAILABLE in result.order_plan.blockers


def test_order_sides_setting_restricts_direction():
    settings = make_settings(strategy={"order_sides": ("SELL",)})
    result, _ = evaluate(settings)

    assert result.order_plan is not None
    assert result.order_plan.orders
    assert all(order.side == "SELL" for order in result.order_plan.orders)


def test_refresh_cancels_previous_cycle_orders_and_closes_positions():
    settings = make_settings(strategy={"refresh_position_policy": "close_all"})
    state = BotState(instrument="XAUUSD", cycle_id="2024-12/2024-W52")
    state.add_order(make_pending())
    state.open_positions["T1"] = make_position()

    result, _ = evaluate(settings, state)

    assert result.refresh is not None
    assert result.refresh.cancelled_order_ids == ("old-order",)
    assert result.refresh.close_position_tickets == ("T1",)
    assert result.refresh.blocked_reasons == ()
    assert result.order_plan is not None and result.order_plan.orders


def test_refresh_resets_used_lines_and_credits():
    settings = make_settings()
    strategy = Strategy(settings)
    state = BotState(instrument="XAUUSD", cycle_id="2024-12/2024-W52")
    state.open_positions["T1"] = make_position()
    state.mark_line_used("XAUUSD:MONTHLY:2025-01:L0", "old", "old-cycle", "BUY")

    result = strategy.evaluate_levels(MONTHLY, WEEKLY, AS_OF, state, MARKET)
    strategy.record_cycle(state, result)

    assert state.cycle_id == "2025-01/2025-W04"
    assert state.used_lines == {}
    assert set(state.pending_orders) == set(result.order_plan.selected)


def test_unset_refresh_policy_still_closes_every_position():
    settings = make_settings(strategy={"refresh_position_policy": None})
    state = BotState(instrument="XAUUSD", cycle_id="2024-12/2024-W52")
    state.open_positions["T1"] = make_position()

    result, _ = evaluate(settings, state)

    assert result.refresh is not None
    assert result.refresh.close_position_tickets == ("T1",)
    assert result.refresh.kept_position_tickets == ()
    assert result.refresh.blocked_reasons == ()


def test_keep_open_policy_is_rejected_by_validation():
    with pytest.raises(ConfigError, match="close_all"):
        make_settings(strategy={"refresh_position_policy": "keep_open"})


def test_no_refresh_when_cycle_is_unchanged():
    settings = make_settings()
    state = BotState(instrument="XAUUSD", cycle_id="2025-01/2025-W04")

    result, _ = evaluate(settings, state)
    assert result.refresh is None


def test_record_cycle_and_no_duplicate_orders_on_reentry():
    settings = make_settings(
        strategy={"order_sides": ("BUY", "SELL")}, orders={"max_pending_orders": 4}
    )
    strategy = Strategy(settings)
    state = BotState(instrument="XAUUSD")

    first = strategy.evaluate_levels(MONTHLY, WEEKLY, AS_OF, state, MARKET)
    strategy.record_cycle(state, first)
    assert state.cycle_id == "2025-01/2025-W04"
    assert len(state.pending_orders) == len(first.order_plan.orders)
    assert state.candidates

    existing = state.pending_order_ids()
    second = strategy.evaluate_levels(MONTHLY, WEEKLY, AS_OF, state, MARKET)
    assert second.order_plan is not None
    assert {order.order_id for order in second.order_plan.orders}.isdisjoint(existing)


def test_standalone_monthly_plan_when_tolerance_resolved():
    settings = make_settings(
        strategy={"order_sides": ("BUY",)}, orders={"max_pending_orders": 2}
    )
    result, _ = evaluate(settings, weekly=far_weekly(), market_price=200.0)

    assert result.order_plan is not None
    assert len(result.order_plan.orders) == 2
    assert all(order.kind == "STANDALONE_MONTHLY" for order in result.order_plan.orders)
    assert [order.entry_price for order in result.order_plan.orders] == pytest.approx(
        [180.5, 170.5]
    )


def test_standalone_weekly_never_produces_an_order():
    settings = make_settings(
        strategy={"order_sides": ("BUY", "SELL")}, orders={"max_pending_orders": 4}
    )
    result, _ = evaluate(settings, weekly=far_weekly(), market_price=290.0)

    assert result.order_plan is not None
    assert all(order.kind != "STANDALONE_WEEKLY" for order in result.order_plan.orders)
    weekly_only = [
        evaluation
        for evaluation in result.evaluations
        if evaluation.candidate.kind is CandidateKind.STANDALONE_WEEKLY
    ]
    assert weekly_only and not any(item.eligible for item in weekly_only)


def test_used_monthly_line_is_not_traded_standalone_again():
    settings = make_settings(
        strategy={"order_sides": ("BUY",)}, orders={"max_pending_orders": 4}
    )
    state = BotState(instrument="XAUUSD", cycle_id="2025-01/2025-W04")
    state.mark_line_used("XAUUSD:MONTHLY:2025-01:L0", "prev", state.cycle_id, "BUY")

    result, _ = evaluate(settings, state=state, weekly=far_weekly(), market_price=200.0)

    used = [
        evaluation
        for evaluation in result.evaluations
        if evaluation.candidate.monthly is not None
        and evaluation.candidate.monthly.index == 0
    ]
    assert used and not used[0].eligible
    assert ReasonCode.MONTHLY_ALREADY_USED in used[0].blockers


# -- permanent Refresh fail-closed coverage -----------------------------------


def test_record_cycle_with_unconfirmed_cancel_preserves_operational_state():
    settings = make_settings()
    strategy = Strategy(settings)
    state = BotState(instrument="XAUUSD", cycle_id="2024-12/2024-W52")
    state.add_order(make_pending())
    state.open_positions["T1"] = make_position()
    state.broker_orders["old-order"] = "old-order"
    state.mark_line_used(
        "XAUUSD:MONTHLY:2025-01:L0", "old", "2024-12/2024-W52", "BUY"
    )

    result = strategy.evaluate_levels(MONTHLY, WEEKLY, AS_OF, state, MARKET)
    advanced = strategy.record_cycle(state, result, cancel_failed=True)

    assert advanced is False
    assert state.cycle_id == "2024-12/2024-W52"
    assert state.used_lines  # credits survive
    assert "old-order" in state.pending_orders
    assert "T1" in state.open_positions
    assert state.broker_orders == {"old-order": "old-order"}


def test_record_cycle_with_open_position_preserves_operational_state():
    settings = make_settings()
    strategy = Strategy(settings)
    state = BotState(instrument="XAUUSD", cycle_id="2024-12/2024-W52")
    state.open_positions["T1"] = make_position()
    state.mark_line_used(
        "XAUUSD:MONTHLY:2025-01:L0", "old", "2024-12/2024-W52", "BUY"
    )

    result = strategy.evaluate_levels(MONTHLY, WEEKLY, AS_OF, state, MARKET)
    advanced = strategy.record_cycle(state, result, positions_closed=False)

    assert advanced is False
    assert state.cycle_id == "2024-12/2024-W52"
    assert state.used_lines
    assert "T1" in state.open_positions


def test_record_cycle_after_confirmed_cancel_and_close_resets_state():
    settings = make_settings()
    strategy = Strategy(settings)
    state = BotState(instrument="XAUUSD", cycle_id="2024-12/2024-W52")
    state.open_positions["T1"] = make_position()
    state.mark_line_used(
        "XAUUSD:MONTHLY:2025-01:L0", "old", "2024-12/2024-W52", "BUY"
    )

    result = strategy.evaluate_levels(MONTHLY, WEEKLY, AS_OF, state, MARKET)
    advanced = strategy.record_cycle(
        state, result, positions_closed=True, cancel_failed=False
    )

    assert advanced is True
    assert state.cycle_id == "2025-01/2025-W04"
    assert state.used_lines == {}
    assert state.open_positions == {}
