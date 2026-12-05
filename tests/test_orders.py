from __future__ import annotations

import pytest

from helpers import evaluate_candidates, far_weekly, make_settings
from xauusd_bot.orders import build_order, order_id_for, plan_orders, select_sides
from xauusd_bot.reasons import ReasonCode
from xauusd_bot.risk import Side


def settings(*, orders=None, costs=None):
    return make_settings(
        strategy={"order_sides": ("BUY", "SELL")},
        orders=orders or {"max_pending_orders": 4},
        costs=costs,
    )


def standalone_evaluation(config, index: int = 1):
    _, evaluations = evaluate_candidates(config, weekly=far_weekly())
    return next(
        item
        for item in evaluations
        if item.candidate.monthly is not None
        and item.candidate.monthly.index == index
    )


def test_buy_limit_is_above_reference_and_sell_below():
    config = settings()
    evaluation = standalone_evaluation(config)

    buy = build_order(evaluation, Side.BUY, 110.0, "cycle", config)
    sell = build_order(evaluation, Side.SELL, 110.0, "cycle", config)

    assert buy.entry_price == pytest.approx(110.5)
    assert sell.entry_price == pytest.approx(109.5)


def test_stop_loss_and_take_profit_for_both_sides():
    config = settings()
    evaluation = standalone_evaluation(config)

    buy = build_order(evaluation, Side.BUY, 110.0, "cycle", config)
    assert buy.stop_loss == pytest.approx(104.5)  # 60 pips = 6.00
    assert buy.take_profit == pytest.approx(116.5)

    sell = build_order(evaluation, Side.SELL, 110.0, "cycle", config)
    assert sell.stop_loss == pytest.approx(115.5)
    assert sell.take_profit == pytest.approx(103.5)


def test_order_ids_are_stable_and_side_specific():
    assert order_id_for("candidate", Side.BUY) == "candidate|BUY"
    assert order_id_for("candidate", "BUY") == "candidate|BUY"
    assert order_id_for("candidate", Side.SELL) == "candidate|SELL"


def test_levels_above_market_sell_and_below_market_buy():
    config = settings()
    _, evaluations = evaluate_candidates(config, weekly=far_weekly())
    plan = plan_orders(evaluations, config, "cycle", market_price=155.0)

    sides = {order.side for order in plan.orders}
    assert sides == {"BUY", "SELL"}
    for order in plan.orders:
        # Confirmed rule: BUY limits sit below the market, SELL limits above it.
        if order.side == "BUY":
            assert order.entry_price < 155.0
        else:
            assert order.entry_price > 155.0


def test_nearest_two_levels_each_side_are_selected():
    config = settings()
    _, evaluations = evaluate_candidates(config, weekly=far_weekly())
    plan = plan_orders(evaluations, config, "cycle", market_price=155.0)

    entries = sorted(order.entry_price for order in plan.orders)
    # Below: 150.5 and 140.5. Above: 159.5 and 169.5.
    assert entries == pytest.approx([140.5, 150.5, 159.5, 169.5])


def test_selection_is_ordered_by_distance_from_market():
    config = settings()
    _, evaluations = evaluate_candidates(config, weekly=far_weekly())
    selection = select_sides(
        [item for item in evaluations if item.eligible], 155.0
    )

    assert [round(distance, 4) for distance, _, _ in selection[Side.BUY]] == [5.0, 15.0]
    assert [round(distance, 4) for distance, _, _ in selection[Side.SELL]] == [5.0, 15.0]


def test_combined_pending_cap_is_never_exceeded():
    config = settings(orders={"max_pending_orders": 2})
    _, evaluations = evaluate_candidates(config, weekly=far_weekly())
    plan = plan_orders(evaluations, config, "cycle", market_price=155.0)

    assert len(plan.orders) == 2
    assert any(
        reason is ReasonCode.PENDING_ORDER_LIMIT_REACHED for _, reason in plan.skipped
    )


def test_pending_cap_without_room_blocks_planning():
    config = settings()
    _, evaluations = evaluate_candidates(config)
    plan = plan_orders(evaluations, config, "cycle", market_price=105.0, pending_count=4)

    assert plan.orders == ()
    assert plan.blockers == (ReasonCode.PENDING_ORDER_LIMIT_REACHED,)


def test_open_position_cap_blocks_new_orders():
    config = settings()
    _, evaluations = evaluate_candidates(config)
    plan = plan_orders(evaluations, config, "cycle", market_price=105.0, open_count=2)

    assert plan.orders == ()
    assert plan.blockers == (ReasonCode.OPEN_POSITION_LIMIT_REACHED,)


def test_missing_market_price_blocks_planning():
    config = settings()
    _, evaluations = evaluate_candidates(config)
    plan = plan_orders(evaluations, config, "cycle", market_price=None)

    assert plan.orders == ()
    assert plan.blockers == (ReasonCode.MARKET_PRICE_UNAVAILABLE,)


def test_existing_orders_are_never_reissued():
    config = settings()
    _, evaluations = evaluate_candidates(config)
    first = plan_orders(evaluations, config, "cycle", market_price=105.0)
    existing = {order.order_id for order in first.orders}
    second = plan_orders(
        evaluations,
        config,
        "cycle",
        market_price=105.0,
        existing_order_ids=existing,
    )

    assert {order.order_id for order in second.orders}.isdisjoint(existing)
    assert second.orders == ()
    assert any(reason is ReasonCode.DUPLICATE_ORDER for _, reason in second.skipped)


def test_order_sides_setting_can_restrict_direction():
    config = make_settings(
        strategy={"order_sides": ("BUY",)}, orders={"max_pending_orders": 4}
    )
    _, evaluations = evaluate_candidates(config, weekly=far_weekly())
    plan = plan_orders(evaluations, config, "cycle", market_price=155.0)

    assert plan.orders
    assert all(order.side == "BUY" for order in plan.orders)
    assert len(plan.orders) == 2


def test_limit_that_would_sit_on_the_wrong_side_is_rejected():
    config = settings()
    _, evaluations = evaluate_candidates(config, weekly=far_weekly())
    # The level at 100 is 0.10 above the market; a SELL limit would be 99.50,
    # i.e. below the market, which is not a valid sell limit.
    plan = plan_orders(evaluations, config, "cycle", market_price=99.90)

    assert all(order.entry_price > 99.90 for order in plan.orders)
    assert len(plan.orders) == 1  # only the 110 level yields a valid sell limit
    assert any(
        reason is ReasonCode.LIMIT_PRICE_ON_WRONG_SIDE for _, reason in plan.skipped
    )


def test_ineligible_candidates_never_produce_orders():
    config = settings()
    _, evaluations = evaluate_candidates(config, weekly=far_weekly())
    plan = plan_orders(evaluations, config, "cycle", market_price=105.0)

    eligible_keys = {item.candidate.key for item in evaluations if item.eligible}
    assert all(order.candidate_key in eligible_keys for order in plan.orders)
    assert all(order.kind != "STANDALONE_WEEKLY" for order in plan.orders)


def test_candidate_exactly_at_market_is_not_selected():
    config = settings()
    _, evaluations = evaluate_candidates(config, weekly=far_weekly())
    plan = plan_orders(evaluations, config, "cycle", market_price=100.0)

    assert all(order.candidate_key != "STANDALONE_MONTHLY|XAUUSD:MONTHLY:2025-01:L0"
               for order in plan.orders)
