from __future__ import annotations

import pytest

from helpers import (
    MONTHLY_PRICES,
    far_weekly,
    near_weekly,
    price_levels,
    standard_monthly,
)
from xauusd_bot.confluence import (
    CandidateKind,
    ReferenceMode,
    build_candidates,
    reference_price,
)
from xauusd_bot.market_data import Timeframe
from xauusd_bot.reasons import ReasonCode
from xauusd_bot.risk import price_to_pips


def test_valid_monthly_weekly_confluence():
    result = build_candidates(standard_monthly(), near_weekly(), tolerance_pips=5.0)
    confluences = [
        candidate
        for candidate in result.candidates
        if candidate.kind is CandidateKind.CONFLUENCE and not candidate.ambiguous
    ]
    assert len(confluences) == 1
    candidate = confluences[0]
    assert candidate.monthly is not None and candidate.monthly.index == 0
    assert candidate.weekly is not None and candidate.weekly.index == 0
    assert candidate.distance_pips == pytest.approx(2.0)
    assert candidate.zone_low == pytest.approx(100.0)
    assert candidate.zone_high == pytest.approx(100.2)


def test_tolerance_is_line_distance_not_total_zone_width():
    result = build_candidates(standard_monthly(), near_weekly(), tolerance_pips=5.0)
    candidate = next(
        item for item in result.candidates if item.kind is CandidateKind.CONFLUENCE
    )
    zone_width_pips = price_to_pips(candidate.zone_high - candidate.zone_low)
    assert zone_width_pips == pytest.approx(candidate.distance_pips)
    assert zone_width_pips != pytest.approx(2 * result.tolerance_pips)


def test_distance_exactly_at_tolerance_is_a_confluence():
    weekly = price_levels(
        [100.5, 111.0, 121.0, 131.0, 141.0, 151.0, 161.0, 171.0, 181.0],
        Timeframe.WEEKLY,
        "2025-W04",
    )
    result = build_candidates(standard_monthly(), weekly, tolerance_pips=5.0)
    candidate = next(
        item for item in result.candidates if item.monthly and item.monthly.index == 0
    )
    assert candidate.kind is CandidateKind.CONFLUENCE
    assert candidate.distance_pips == pytest.approx(5.0)


def test_distance_beyond_tolerance_is_standalone_monthly():
    weekly = price_levels(
        [100.51, 111.0, 121.0, 131.0, 141.0, 151.0, 161.0, 171.0, 181.0],
        Timeframe.WEEKLY,
        "2025-W04",
    )
    result = build_candidates(standard_monthly(), weekly, tolerance_pips=5.0)
    candidate = next(
        item for item in result.candidates if item.monthly and item.monthly.index == 0
    )
    assert candidate.kind is CandidateKind.STANDALONE_MONTHLY


def test_standalone_monthly_when_no_weekly_overlaps():
    result = build_candidates(standard_monthly(), far_weekly(), tolerance_pips=5.0)
    monthly = [
        candidate
        for candidate in result.candidates
        if candidate.kind is CandidateKind.STANDALONE_MONTHLY
    ]
    assert len(monthly) == 9
    assert [candidate.monthly.index for candidate in monthly] == list(range(9))
    assert result.monthly_without_weekly == standard_monthly().levels


def test_weekly_without_monthly_is_never_a_confluence():
    result = build_candidates(standard_monthly(), far_weekly(), tolerance_pips=5.0)
    weekly = [
        candidate
        for candidate in result.candidates
        if candidate.kind is CandidateKind.STANDALONE_WEEKLY
    ]
    assert len(weekly) == 9
    assert all(
        candidate.kind is not CandidateKind.CONFLUENCE for candidate in weekly
    )
    assert {candidate.weekly.level_id for candidate in weekly} == {
        level.level_id for level in far_weekly().levels
    }


def test_missing_tolerance_blocks_detection():
    result = build_candidates(standard_monthly(), near_weekly(), tolerance_pips=None)
    assert result.candidates == ()
    assert result.blocked_reasons == (ReasonCode.CONFLUENCE_TOLERANCE_UNDEFINED,)


def test_ambiguous_confluence_is_detected_not_resolved():
    weekly = price_levels(
        [100.2, 100.3, 121.0, 131.0, 141.0, 151.0, 161.0, 171.0, 181.0],
        Timeframe.WEEKLY,
        "2025-W04",
    )
    result = build_candidates(standard_monthly(), weekly, tolerance_pips=5.0)

    for_monthly_l0 = [
        candidate
        for candidate in result.candidates
        if candidate.monthly is not None and candidate.monthly.index == 0
    ]
    assert len(for_monthly_l0) == 1
    ambiguous = for_monthly_l0[0]
    assert ambiguous.kind is CandidateKind.CONFLUENCE
    assert ambiguous.ambiguous is True
    assert len(ambiguous.ambiguous_weekly) == 2
    assert ambiguous.weekly is None
    # An ambiguous Monthly line is not re-offered as standalone.
    assert all(
        candidate.kind is not CandidateKind.STANDALONE_MONTHLY
        for candidate in for_monthly_l0
    )
    # Weekly lines that matched a Monthly line are not standalone.
    standalone_weekly_ids = {
        candidate.weekly.level_id
        for candidate in result.candidates
        if candidate.kind is CandidateKind.STANDALONE_WEEKLY
    }
    assert ambiguous.ambiguous_weekly[0] not in standalone_weekly_ids
    assert ambiguous.ambiguous_weekly[1] not in standalone_weekly_ids


def test_no_duplicate_candidates():
    result = build_candidates(standard_monthly(), near_weekly(), tolerance_pips=5.0)
    keys = [candidate.key for candidate in result.candidates]
    assert len(keys) == len(set(keys))


def test_entry_reference_modes():
    result = build_candidates(standard_monthly(), near_weekly(), tolerance_pips=5.0)
    candidate = next(
        item for item in result.candidates if item.kind is CandidateKind.CONFLUENCE
    )

    assert reference_price(candidate, ReferenceMode.MONTHLY) == pytest.approx(100.0)
    assert reference_price(candidate, ReferenceMode.WEEKLY) == pytest.approx(100.2)
    assert reference_price(candidate, ReferenceMode.MIDPOINT) == pytest.approx(100.1)
    assert reference_price(candidate, None) is None

    standalone = next(
        item for item in result.candidates if item.kind is CandidateKind.STANDALONE_MONTHLY
    )
    assert reference_price(standalone, None) == pytest.approx(MONTHLY_PRICES[1])
    assert reference_price(standalone, "midpoint") == pytest.approx(MONTHLY_PRICES[1])
