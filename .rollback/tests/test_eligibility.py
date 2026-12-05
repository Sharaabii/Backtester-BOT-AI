from __future__ import annotations

import pytest

from helpers import (
    evaluate_candidates,
    far_weekly,
    make_settings,
    price_levels,
    standard_monthly,
)
from xauusd_bot.confluence import CandidateKind
from xauusd_bot.eligibility import Evaluation
from xauusd_bot.market_data import Timeframe
from xauusd_bot.reasons import ReasonCode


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
    _, evaluations = evaluate_candidates(settings)
    evaluation = _by_monthly(evaluations, 0)

    assert evaluation.candidate.kind is CandidateKind.CONFLUENCE
    assert evaluation.rule_reason is ReasonCode.VALID_CONFLUENCE
    assert evaluation.blockers == ()
    assert evaluation.eligible is True
    assert evaluation.reference_price == pytest.approx(100.1)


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


def test_missing_confluence_reference_blocks_execution():
    settings = make_settings(strategy={"confluence_entry_reference": None})
    _, evaluations = evaluate_candidates(settings)
    evaluation = _by_monthly(evaluations, 0)

    assert evaluation.rule_reason is ReasonCode.VALID_CONFLUENCE
    assert ReasonCode.CONFLUENCE_ENTRY_REFERENCE_UNDEFINED in evaluation.blockers
    assert evaluation.eligible is False
    assert evaluation.reference_price is None


def test_missing_ownership_blocks_confluence_but_not_standalone_monthly():
    settings = make_settings(strategy={"line_credit_ownership": None})
    _, evaluations = evaluate_candidates(settings)

    confluence = _by_monthly(evaluations, 0)
    assert ReasonCode.CONFLUENCE_OWNERSHIP_UNDEFINED in confluence.blockers
    assert confluence.eligible is False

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
