"""Session-aware first-period completeness for incremental aggregation.

A leading Monthly/Weekly bucket may only be published when every expected
*trading date* before the first available bar is a calendar closure.  These
tests pin the January 2005 decision, the 2004-W53 exclusion and the
conservative fallback when no calendar is supplied.
"""

from __future__ import annotations

from datetime import datetime, timedelta

from xauusd_bot.market_data import Candle
from xauusd_bot.session_calendar import (
    CalendarOverride,
    SessionCalendar,
    leading_period_gap,
)
from xauusd_bot.streaming import IncrementalPeriodAggregator


def calendar(**overrides) -> SessionCalendar:
    values = dict(
        timezone="America/New_York",
        open_time="18:00",
        close_time="17:00",
        buffer_minutes=15,
    )
    values.update(overrides)
    return SessionCalendar(**values)


def bars(start: datetime, end: datetime) -> list[Candle]:
    out: list[Candle] = []
    moment = start
    while moment <= end:
        out.append(Candle(moment, 100.0, 110.0, 90.0, 105.0, 0.0))
        moment += timedelta(minutes=15)
    return out


def aggregate(
    selected: SessionCalendar | None,
    start: datetime,
    end: datetime,
    advance_to: datetime,
) -> IncrementalPeriodAggregator:
    aggregator = IncrementalPeriodAggregator("XAUUSD", calendar=selected)
    for candle in bars(start, end):
        aggregator.add(candle)
    aggregator.advance_to(advance_to)
    return aggregator


# -- calendar helper ---------------------------------------------------------


def test_weekend_only_prefix_gap_has_no_missing_trading_date():
    gap = leading_period_gap(
        calendar(), datetime(2005, 1, 1), datetime(2005, 1, 2, 21, 0)
    )
    assert gap == [], "1 January 2005 was a Saturday; nothing was traded"


def test_missing_weekdays_are_reported_for_the_leading_week():
    gap = leading_period_gap(
        calendar(), datetime(2004, 12, 27), datetime(2005, 1, 2, 21, 0)
    )
    assert [day.isoformat() for day in gap] == [
        "2004-12-27",
        "2004-12-28",
        "2004-12-29",
        "2004-12-30",
        "2004-12-31",
    ]


def test_configured_holiday_removes_the_missing_session():
    selected = calendar(
        overrides={
            datetime(2005, 1, 3).date(): CalendarOverride(
                day=datetime(2005, 1, 3).date(),
                status="CLOSED",
                description="test closure",
            )
        }
    )
    gap = leading_period_gap(selected, datetime(2005, 1, 1), datetime(2005, 1, 4, 0, 0))
    assert gap == [], "the only weekday in the prefix was a configured closure"


def test_without_a_calendar_the_leading_gap_cannot_be_proven():
    gap = leading_period_gap(None, datetime(2005, 1, 1), datetime(2005, 1, 2, 21, 0))
    assert gap, "no calendar means the leading bucket stays conservative"


# -- aggregator behaviour ----------------------------------------------------


def test_january_2005_monthly_period_is_published_from_a_sunday_start():
    aggregator = aggregate(
        calendar(),
        datetime(2005, 1, 2, 21, 0),
        datetime(2005, 1, 31, 23, 45),
        datetime(2005, 2, 1),
    )
    assert aggregator.monthly is not None
    assert aggregator.monthly.period == "2005-01"
    assert aggregator.excluded_partial["MONTHLY"] == 0
    assert "accepted" in aggregator.leading_notes["MONTHLY"]


def test_2004_w53_is_still_excluded_because_december_sessions_are_missing():
    aggregator = aggregate(
        calendar(),
        datetime(2005, 1, 2, 21, 0),
        datetime(2005, 1, 31, 23, 45),
        datetime(2005, 2, 1),
    )
    assert aggregator.excluded_partial["WEEKLY"] == 1
    assert "missed trading date" in aggregator.leading_notes["WEEKLY"]
    assert all(
        level_set.period != "2004-W53"
        for level_set in [aggregator.weekly]
        if level_set is not None
    )


def test_a_genuinely_incomplete_leading_month_stays_excluded():
    # Dataset starts on Tuesday 4 January: Monday 3 January is a real trading
    # session that the file does not contain.
    aggregator = aggregate(
        calendar(),
        datetime(2005, 1, 4, 0, 0),
        datetime(2005, 1, 31, 23, 45),
        datetime(2005, 2, 1),
    )
    assert aggregator.monthly is None or aggregator.monthly.period != "2005-01"
    assert aggregator.excluded_partial["MONTHLY"] == 1
    assert "missed trading date" in aggregator.leading_notes["MONTHLY"]


def test_without_a_calendar_the_leading_month_stays_excluded():
    aggregator = aggregate(
        None,
        datetime(2005, 1, 2, 21, 0),
        datetime(2005, 1, 31, 23, 45),
        datetime(2005, 2, 1),
    )
    assert aggregator.excluded_partial["MONTHLY"] == 1
    assert aggregator.monthly is None


def test_an_ordinary_complete_month_is_published():
    aggregator = aggregate(
        calendar(),
        datetime(2005, 2, 1, 0, 0),
        datetime(2005, 2, 28, 23, 45),
        datetime(2005, 3, 1),
    )
    assert aggregator.monthly is not None
    assert aggregator.monthly.period == "2005-02"
    assert aggregator.excluded_partial["MONTHLY"] == 0
    # 1 February 2005 was a Tuesday, so the first *weekly* bucket started on
    # Monday 31 January and is genuinely missing a trading date.
    assert aggregator.excluded_partial["WEEKLY"] == 1
    assert aggregator.published_count["WEEKLY"] >= 3


def test_an_ordinary_complete_week_is_published():
    aggregator = aggregate(
        calendar(),
        datetime(2005, 2, 7, 0, 0),  # Monday
        datetime(2005, 2, 11, 23, 45),
        datetime(2005, 2, 14),
    )
    assert aggregator.excluded_partial["WEEKLY"] == 0
    assert aggregator.published_count["WEEKLY"] == 1
    assert aggregator.weekly is not None
    assert aggregator.weekly.period == "2005-W06"
