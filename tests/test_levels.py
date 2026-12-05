from __future__ import annotations

from datetime import datetime

import pytest

from helpers import candle, daily
from xauusd_bot.levels import LEVEL_COUNT, compute_levels, last_closed_levels
from xauusd_bot.market_data import (
    Candle,
    MarketDataError,
    Timeframe,
    aggregate,
    last_closed_candle,
    period_label,
)


def test_monthly_levels_are_nine_equal_divisions():
    candle_ = candle(datetime(2025, 1, 1), 150, 180, 100, 120)
    level_set = compute_levels(candle_, Timeframe.MONTHLY, "XAUUSD")

    assert LEVEL_COUNT == 9
    assert len(level_set.levels) == 9
    assert [level.index for level in level_set.levels] == list(range(9))
    assert level_set.levels[0].price == pytest.approx(100)
    assert level_set.levels[4].price == pytest.approx(140)
    assert level_set.levels[8].price == pytest.approx(180)
    assert level_set.step == pytest.approx(10)
    for index, level in enumerate(level_set.levels):
        assert level.price == pytest.approx(100 + index * 10)


def test_weekly_levels_are_nine_equal_divisions():
    candle_ = candle(datetime(2025, 4, 21), 140, 148, 131, 143)
    level_set = compute_levels(candle_, Timeframe.WEEKLY, "XAUUSD")

    assert len(level_set.levels) == 9
    assert level_set.levels[0].price == pytest.approx(131)
    assert level_set.levels[8].price == pytest.approx(148)
    assert level_set.levels[4].price == pytest.approx(131 + 4 * (17 / 8))
    assert level_set.period == "2025-W17"


def test_level_identifiers_are_unique_and_stable():
    candle_ = candle(datetime(2025, 1, 1), 150, 180, 100, 120)
    first = compute_levels(candle_, Timeframe.MONTHLY, "XAUUSD")
    second = compute_levels(candle_, Timeframe.MONTHLY, "XAUUSD")

    ids = [level.level_id for level in first.levels]
    assert len(set(ids)) == 9
    assert ids == [level.level_id for level in second.levels]
    assert ids[0] == "XAUUSD:MONTHLY:2025-01:L0"
    assert ids[8] == "XAUUSD:MONTHLY:2025-01:L8"

    weekly = compute_levels(candle_, Timeframe.WEEKLY, "XAUUSD")
    assert weekly.levels[0].level_id == "XAUUSD:WEEKLY:2025-W01:L0"
    assert set(ids).isdisjoint({level.level_id for level in weekly.levels})


def test_only_completed_monthly_candle_is_used():
    candles = aggregate(
        [
            daily(2025, 1, 2, 150, 180, 100, 120),
            daily(2025, 2, 3, 120, 190, 110, 130),
        ],
        Timeframe.MONTHLY,
    )

    # January is still forming in January: nothing is closed yet.
    assert (
        last_closed_levels(candles, Timeframe.MONTHLY, "XAUUSD", datetime(2025, 1, 15))
        is None
    )

    january = last_closed_levels(
        candles, Timeframe.MONTHLY, "XAUUSD", datetime(2025, 2, 3)
    )
    assert january is not None
    assert january.period == "2025-01"
    assert january.candle.high == 180

    march = last_closed_levels(candles, Timeframe.MONTHLY, "XAUUSD", datetime(2025, 3, 1))
    assert march is not None
    assert march.period == "2025-02"


def test_only_completed_weekly_candle_is_used():
    candles = aggregate(
        [
            daily(2025, 1, 20, 140, 148, 131, 143),
            daily(2025, 1, 27, 143, 155, 135, 150),
        ],
        Timeframe.WEEKLY,
    )
    assert period_label(Timeframe.WEEKLY, datetime(2025, 1, 20)) == "2025-W04"

    mid_week = last_closed_levels(candles, Timeframe.WEEKLY, "XAUUSD", datetime(2025, 1, 31))
    assert mid_week is not None
    assert mid_week.period == "2025-W04"
    assert mid_week.candle.high == 148

    after_week = last_closed_levels(candles, Timeframe.WEEKLY, "XAUUSD", datetime(2025, 2, 3))
    assert after_week is not None
    assert after_week.period == "2025-W05"
    assert after_week.candle.high == 155


def test_levels_never_look_ahead():
    candles = aggregate(
        [
            daily(2025, 1, 2, 150, 180, 100, 120),
            daily(2025, 2, 3, 120, 999, 90, 130),
        ],
        Timeframe.MONTHLY,
    )
    level_set = last_closed_levels(candles, Timeframe.MONTHLY, "XAUUSD", datetime(2025, 2, 3))
    assert level_set is not None
    assert level_set.period == "2025-01"
    assert level_set.levels[8].price == pytest.approx(180)
    assert all(level.price <= 180 for level in level_set.levels)

    # February only becomes visible once its period has completed.
    february = last_closed_levels(candles, Timeframe.MONTHLY, "XAUUSD", datetime(2025, 3, 1))
    assert february is not None
    assert february.period == "2025-02"
    assert february.levels[8].price == pytest.approx(999)


def test_no_completed_candle_returns_none():
    candles = [daily(2025, 1, 2, 150, 180, 100, 120)]
    monthly_candles = aggregate(candles, Timeframe.MONTHLY)
    assert (
        last_closed_levels(monthly_candles, Timeframe.MONTHLY, "XAUUSD", datetime(2025, 1, 20))
        is None
    )
    assert (
        last_closed_candle(monthly_candles, Timeframe.MONTHLY, datetime(2025, 1, 20)) is None
    )


def test_invalid_candle_is_rejected():
    with pytest.raises(MarketDataError):
        Candle(datetime(2025, 1, 1), 100, 90, 110, 100)
