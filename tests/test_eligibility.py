from __future__ import annotations

from datetime import datetime

import pytest

from helpers import (
    evaluate_candidates,
    far_weekly,
    make_settings,
    price_levels,
    standard_monthly,
)
from xauusd_bot.confluence import CandidateKind, build_candidates
from xauusd_bot.eligibility import EligibilityEngine, Evaluation
from xauusd_bot.market_data import Timeframe
from xauusd_bot.reasons import ReasonCode
from xauusd_bot.state import BotState
from xauusd_bot.strategy import Strategy


def _by_monthly(evaluations: tuple[Evaluation, ...], index: int) -> Evaluation:
    matches = [
        evaluation
        for evaluation in evaluations
        if evaluation.candidate.monthly is not None
        and evaluation.candidate.monthly.index == index
    ]
    assert len(matches) == 1, f"expected exactly one candidate for Monthly L{index}"
    return matches[0]


def test_rule_a_confluence_is_eligible():
    settings = make_settings()
    _, evaluations = evaluate_candidates(settings, market_price=105.0)
    evaluation = _by_monthly(evaluations, 0)

    assert evaluation.candidate.kind is CandidateKind.CONFLUENCE
    assert evaluation.rule_reason is ReasonCode.VALID_CONFLUENCE
    assert evaluation.blockers == ()
    assert evaluation.eligible is True
    assert evaluation.reference_price == pytest.approx(100.2)


def test_rule_b_standalone_monthly_is_eligible():
    settings = make_settings()
    _, evaluations = evaluate_candidates(settings)
    evaluation = _by_monthly(evaluations, 1)

    assert evaluation.candidate.kind is CandidateKind.STANDALONE_MONTHLY
    assert evaluation.rule_reason is ReasonCode.VALID_STANDALONE_MONTHLY
    assert evaluation.eligible is True
    assert evaluation.reference_price == pytest.approx(110.0)


def test_rule_c_standalone_weekly_is_always_rejected():
    settings = make_settings()
    _, evaluations = evaluate_candidates(settings)
    weekly = [
        evaluation
        for evaluation in evaluations
        if evaluation.candidate.kind is CandidateKind.STANDALONE_WEEKLY
    ]
    assert weekly
    for evaluation in weekly:
        assert evaluation.rule_reason is ReasonCode.REJECTED_STANDALONE_WEEKLY
        assert evaluation.eligible is False


def test_monthly_in_a_confluence_has_no_second_standalone_candidate():
    settings = make_settings()
    _, evaluations = evaluate_candidates(settings)
    l0 = [
        evaluation
        for evaluation in evaluations
        if evaluation.candidate.monthly is not None
        and evaluation.candidate.monthly.index == 0
    ]
    assert len(l0) == 1
    assert l0[0].candidate.kind is CandidateKind.CONFLUENCE


def test_ambiguous_matching_is_safely_blocked():
    settings = make_settings()
    weekly = price_levels(
        [100.2, 100.3, 121.0, 131.0, 141.0, 151.0, 161.0, 171.0, 181.0],
        Timeframe.WEEKLY,
        "2025-W04",
    )
    _, evaluations = evaluate_candidates(settings, weekly=weekly)
    evaluation = _by_monthly(evaluations, 0)

    assert evaluation.rule_reason is ReasonCode.AMBIGUOUS_CONFLUENCE
    assert evaluation.eligible is False
    assert evaluation.reference_price is None


def test_missing_tolerance_is_safely_blocked():
    settings = make_settings(strategy={"confluence_tolerance_pips": None})
    confluence, evaluations = evaluate_candidates(settings)

    assert confluence.blocked_reasons == (ReasonCode.CONFLUENCE_TOLERANCE_UNDEFINED,)
    assert confluence.candidates == ()
    assert evaluations == ()


def test_missing_confluence_reference_no_longer_blocks_execution():
    settings = make_settings(strategy={"confluence_entry_reference": None})
    _, evaluations = evaluate_candidates(settings, market_price=105.0)
    evaluation = _by_monthly(evaluations, 0)

    assert evaluation.rule_reason is ReasonCode.VALID_CONFLUENCE
    assert ReasonCode.CONFLUENCE_ENTRY_REFERENCE_UNDEFINED not in evaluation.blockers
    assert evaluation.eligible is True
    assert evaluation.reference_price == pytest.approx(100.2)


def test_missing_ownership_no_longer_blocks_confluence():
    settings = make_settings(strategy={"line_credit_ownership": None})
    _, evaluations = evaluate_candidates(settings, market_price=105.0)

    confluence = _by_monthly(evaluations, 0)
    assert ReasonCode.CONFLUENCE_OWNERSHIP_UNDEFINED not in confluence.blockers
    assert confluence.eligible is True

    standalone = _by_monthly(evaluations, 1)
    assert standalone.eligible is True


def test_used_monthly_line_is_blocked():
    settings = make_settings()
    used = (standard_monthly().levels[1].level_id,)
    _, evaluations = evaluate_candidates(settings, used=used)
    evaluation = _by_monthly(evaluations, 1)

    assert evaluation.blockers == (ReasonCode.MONTHLY_ALREADY_USED,)
    assert evaluation.eligible is False


def test_standalone_monthly_needs_no_confluence_reference():
    settings = make_settings(
        strategy={
            "confluence_entry_reference": None,
            "line_credit_ownership": None,
        }
    )
    _, evaluations = evaluate_candidates(settings, weekly=far_weekly())
    for evaluation in evaluations:
        if evaluation.candidate.kind is CandidateKind.STANDALONE_MONTHLY:
            assert evaluation.eligible is True
            assert evaluation.blockers == ()


def test_no_weekly_line_is_ever_eligible_with_near_weekly():
    settings = make_settings()
    _, evaluations = evaluate_candidates(settings)
    assert all(
        not evaluation.eligible
        for evaluation in evaluations
        if evaluation.candidate.kind is CandidateKind.STANDALONE_WEEKLY
    )


# -- permanent eligibility edge-case coverage (C-Final) -----------------------


def _standalone_evaluations(market_price, used=()):
    settings = make_settings()
    confluence = build_candidates(
        standard_monthly(), far_weekly(), settings.strategy.confluence_tolerance_pips
    )
    engine = EligibilityEngine(
        settings.strategy.confluence_entry_reference,
        settings.strategy.line_credit_ownership,
    )
    return engine.evaluate(confluence.candidates, used, market_price)


def test_market_price_none_blocks_a_line_used_for_buy():
    line = standard_monthly().levels[1].level_id  # price 110
    evaluations = _standalone_evaluations(None, used=(f"{line}|BUY",))
    evaluation = _by_monthly(evaluations, 1)
    assert ReasonCode.MONTHLY_ALREADY_USED in evaluation.blockers


def test_market_price_none_blocks_a_line_used_for_sell():
    line = standard_monthly().levels[1].level_id
    evaluations = _standalone_evaluations(None, used=(f"{line}|SELL",))
    evaluation = _by_monthly(evaluations, 1)
    assert ReasonCode.MONTHLY_ALREADY_USED in evaluation.blockers


def test_market_price_none_does_not_guess_a_side():
    line = standard_monthly().levels[1].level_id
    evaluation = _by_monthly(_standalone_evaluations(None), 1)
    assert ReasonCode.MONTHLY_ALREADY_USED not in evaluation.blockers
    # With no direction, a credit on either side must still block it.
    blocked_buy = _by_monthly(_standalone_evaluations(None, used=(f"{line}|BUY",)), 1)
    blocked_sell = _by_monthly(_standalone_evaluations(None, used=(f"{line}|SELL",)), 1)
    assert ReasonCode.MONTHLY_ALREADY_USED in blocked_buy.blockers
    assert ReasonCode.MONTHLY_ALREADY_USED in blocked_sell.blockers


def test_reference_at_market_price_is_blocked():
    line = standard_monthly().levels[1].level_id  # price 110 == market
    evaluation = _by_monthly(_standalone_evaluations(110.0), 1)
    assert evaluation.reference_price == pytest.approx(110.0)
    assert ReasonCode.LINE_AT_MARKET_PRICE in evaluation.blockers
    assert evaluation.eligible is False


def test_reference_at_market_price_produces_no_order_and_uses_no_credit():
    settings = make_settings(strategy={"order_sides": ("BUY", "SELL")})
    state = BotState(instrument="XAUUSD")
    result = Strategy(settings).evaluate_levels(
        standard_monthly(), far_weekly(), datetime(2025, 2, 3), state, market_price=110.0
    )
    assert result.order_plan is not None
    assert all(
        order.reference_price != pytest.approx(110.0)
        for order in result.order_plan.orders
    )
    assert state.used_lines == {}


def test_reference_below_market_maps_to_buy_credit():
    line = standard_monthly().levels[1].level_id  # 110 below market 200 -> BUY
    blocked = _by_monthly(_standalone_evaluations(200.0, used=(f"{line}|BUY",)), 1)
    allowed = _by_monthly(_standalone_evaluations(200.0, used=(f"{line}|SELL",)), 1)
    assert ReasonCode.MONTHLY_ALREADY_USED in blocked.blockers
    assert ReasonCode.MONTHLY_ALREADY_USED not in allowed.blockers


def test_reference_above_market_maps_to_sell_credit():
    line = standard_monthly().levels[1].level_id  # 110 above market 50 -> SELL
    blocked = _by_monthly(_standalone_evaluations(50.0, used=(f"{line}|SELL",)), 1)
    allowed = _by_monthly(_standalone_evaluations(50.0, used=(f"{line}|BUY",)), 1)
    assert ReasonCode.MONTHLY_ALREADY_USED in blocked.blockers
    assert ReasonCode.MONTHLY_ALREADY_USED not in allowed.blockers


def test_used_both_sides_blocks_both_directions():
    line = standard_monthly().levels[1].level_id
    blocked = _by_monthly(
        _standalone_evaluations(200.0, used=(f"{line}|BUY", f"{line}|SELL")), 1
    )
    assert ReasonCode.MONTHLY_ALREADY_USED in blocked.blockers
