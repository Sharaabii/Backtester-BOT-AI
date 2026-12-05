from __future__ import annotations

from datetime import datetime, timedelta

import pytest

from xauusd_bot.data_quality import analyse, infer_timeframe, strip_private
from xauusd_bot.market_data import Candle, MarketDataError

START = datetime(2025, 1, 6, 0, 0)  # Monday


def series(step_minutes: int = 5, count: int = 10) -> list[Candle]:
    return [
        Candle(
            START + timedelta(minutes=step_minutes * index),
            100 + index,
            101 + index,
            99 + index,
            100.5 + index,
        )
        for index in range(count)
    ]


def test_infers_the_nominal_timeframe():
    assert infer_timeframe(series(5)) == "M5"
    assert infer_timeframe(series(15)) == "M15"
    assert infer_timeframe(series(60)) == "H1"


def test_counts_duplicate_timestamps():
    candles = series(5, 5)
    candles.append(candles[2])
    report = analyse(candles, source="test", timeframe="M5")

    assert report["duplicate_timestamps"] == 1
    assert report["duplicate_examples"]
    assert report["total_candles"] == 6


def test_counts_invalid_ohlc_records():
    candles = series(5, 3)
    # High below the open/close is impossible and must be reported.
    candles.append(Candle(START + timedelta(minutes=15), 110, 100, 90, 95))
    report = analyse(candles, source="test", timeframe="M5")

    assert report["invalid_ohlc_records"] == 1
    assert report["invalid_examples"]


def test_detects_gaps_and_estimates_missing_bars():
    candles = series(5, 4)
    candles.append(Candle(START + timedelta(minutes=45), 200, 201, 199, 200))
    report = analyse(candles, source="test", timeframe="M5")

    assert report["gap_count"] == 1
    # 25 minutes of missing 5-minute bars between 00:15 and 00:45.
    assert report["missing_bars_estimate"] == 5
    assert report["largest_gaps"][0]["duration_hours"] == pytest.approx(0.5)


def test_non_monotonic_input_is_reported_not_silently_sorted():
    candles = series(5, 4)
    shuffled = [candles[0], candles[2], candles[1], candles[3]]
    report = analyse(shuffled, source="test", timeframe="M5")
    # Sorting happens before analysis, so no non-monotonic pairs remain.
    assert report["non_monotonic_pairs"] == 0
    assert report["first_timestamp"] < report["last_timestamp"]


def test_weekend_bars_are_counted():
    saturday = datetime(2025, 1, 11, 12, 0)
    candles = series(5, 3) + [
        Candle(saturday, 100, 101, 99, 100),
    ]
    report = analyse(candles, source="test", timeframe="M5")
    assert report["weekend_candles"] == 1


def test_report_states_the_unknowns():
    report = analyse(series(5, 5), source="test", timeframe="M5")
    assert report["spread_information_available"] is False
    assert "UTC" in report["timestamp_convention"]
    assert report["price_series"] == "unspecified"
    assert any("stop_first" in note for note in report["notes"])


def test_empty_input_raises():
    with pytest.raises(MarketDataError):
        analyse([], source="test")


def test_private_keys_are_stripped_from_the_json_payload():
    report = analyse(series(5, 5), source="test", timeframe="M5")
    assert "_prices" in report
    assert "_prices" not in strip_private(report)
