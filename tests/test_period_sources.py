"""Native Monthly/Weekly reference levels must be independent of M15."""

from __future__ import annotations

import csv
from datetime import datetime
from pathlib import Path

import pytest

from xauusd_bot.period_sources import NativePeriodLevelFeed, PeriodSourceError
from xauusd_bot.config import load_settings
from xauusd_bot.backtest import BacktestError, run_simulation

HEADER = (
    "timestamp,bid_open,bid_high,bid_low,bid_close,bid_volume,"
    "ask_open,ask_high,ask_low,ask_close,ask_volume,spread_close"
)


def _row(timestamp: str, *, high: float, low: float, opening: float, closing: float) -> list[str]:
    spread = 0.25
    return [
        timestamp,
        str(opening), str(high), str(low), str(closing), "10",
        str(opening + spread), str(high + spread), str(low + spread),
        str(closing + spread), "10", str(spread),
    ]


def _write(path: Path, rows: list[list[str]]) -> None:
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(HEADER.split(","))
        writer.writerows(rows)


@pytest.fixture()
def native_sources(tmp_path: Path) -> tuple[Path, Path]:
    monthly = tmp_path / "XAUUSD_1M.csv"
    weekly = tmp_path / "XAUUSD_1W.csv"
    _write(
        monthly,
        [
            _row("2024-01-01 00:00:00", opening=100, high=130, low=90, closing=110),
            _row("2024-02-01 00:00:00", opening=110, high=140, low=100, closing=120),
        ],
    )
    _write(
        weekly,
        [
            _row("2024-01-01 00:00:00", opening=100, high=120, low=95, closing=110),
            _row("2024-01-08 00:00:00", opening=110, high=125, low=105, closing=115),
        ],
    )
    return monthly, weekly


def test_native_levels_are_not_published_before_the_native_period_closes(native_sources):
    monthly_path, weekly_path = native_sources
    feed = NativePeriodLevelFeed(monthly_path, weekly_path)

    feed.advance_to(datetime(2024, 1, 7, 23, 59, 59))
    assert feed.monthly is None
    assert feed.weekly is None

    feed.advance_to(datetime(2024, 1, 8, 0, 0, 0))
    assert feed.monthly is None
    assert feed.weekly is not None
    assert feed.weekly.period == "2024-W01"

    feed.advance_to(datetime(2024, 2, 1, 0, 0, 0))
    assert feed.monthly is not None
    assert feed.monthly.period == "2024-01"
    # The latest available native weekly source candle is W02; the feed does
    # not synthesize missing future weeks from Monthly or M15 data.
    assert feed.weekly.period == "2024-W02"


def test_levels_use_bid_high_low_from_native_timeframe_files(native_sources):
    monthly_path, weekly_path = native_sources
    feed = NativePeriodLevelFeed(monthly_path, weekly_path)
    feed.advance_to(datetime(2024, 2, 1, 0, 0, 0))

    monthly = feed.monthly
    weekly = feed.weekly
    assert monthly is not None and weekly is not None
    assert monthly.candle.high == pytest.approx(130)
    assert monthly.candle.low == pytest.approx(90)
    assert [level.price for level in monthly.levels] == pytest.approx(
        [90, 95, 100, 105, 110, 115, 120, 125, 130]
    )
    assert weekly.candle.high == pytest.approx(125)
    assert weekly.candle.low == pytest.approx(105)
    assert [level.price for level in weekly.levels] == pytest.approx(
        [105, 107.5, 110, 112.5, 115, 117.5, 120, 122.5, 125]
    )


def test_m15_execution_candles_are_ignored_by_native_level_feed(native_sources):
    monthly_path, weekly_path = native_sources
    feed = NativePeriodLevelFeed(monthly_path, weekly_path)
    feed.advance_to(datetime(2024, 2, 1, 0, 0, 0))
    before = (feed.monthly.to_dict(), feed.weekly.to_dict())

    # Deliberately pass a hostile M15-like object; native levels must not inspect it.
    class PoisonExecutionCandle:
        high = 999_999.0
        low = 0.0001

    for _ in range(10):
        feed.add(PoisonExecutionCandle())

    after = (feed.monthly.to_dict(), feed.weekly.to_dict())
    assert after == before
    assert feed.execution_candles_ignored == 10
    assert feed.to_dict()["execution_candles_used_for_levels"] == 0


def test_native_sources_reject_missing_calendar_periods(native_sources):
    monthly_path, weekly_path = native_sources
    _write(
        monthly_path,
        [_row("2024-01-01 00:00:00", opening=100, high=130, low=90, closing=110),
         _row("2024-03-01 00:00:00", opening=110, high=140, low=100, closing=120)],
    )
    with pytest.raises(PeriodSourceError, match="missing or overlapping MONTHLY"):
        NativePeriodLevelFeed(monthly_path, weekly_path)


def test_shipped_config_uses_native_sources_and_disables_legacy_m15_aggregation():
    root = Path(__file__).resolve().parents[1]
    settings = load_settings(root / "config" / "default.yaml")

    assert settings.data.base_timeframe == "M15"
    assert settings.data.base_csv == "data/XAUUSD_15m.csv"
    assert settings.monthly_levels_path() == root / "data" / "XAUUSD_1M.csv"
    assert settings.weekly_levels_path() == root / "data" / "XAUUSD_1W.csv"
    assert settings.monthly_levels_path().is_file()
    assert settings.weekly_levels_path().is_file()
    assert settings.data.legacy_period_aggregation_enabled is False
    assert settings.data.display_timezone == "Asia/Tehran"
    assert settings.to_dict()["data"]["execution_feed_role"] == "execution_only_not_used_for_period_levels"


def test_native_source_metadata_contains_hashes_for_both_timeframes(native_sources):
    monthly_path, weekly_path = native_sources
    feed = NativePeriodLevelFeed(monthly_path, weekly_path)

    assert feed.metadata["source_mode"] == "native_timeframe_files"
    assert feed.metadata["monthly"]["timeframe"] == "MONTHLY"
    assert feed.metadata["weekly"]["timeframe"] == "WEEKLY"
    assert len(feed.metadata["monthly"]["sha256"]) == 64
    assert len(feed.metadata["weekly"]["sha256"]) == 64


def test_production_style_replay_fails_closed_when_native_sources_are_missing():
    from dataclasses import replace

    root = Path(__file__).resolve().parents[1]
    settings = load_settings(root / "config" / "default.yaml")
    disabled_native = replace(
        settings,
        data=replace(
            settings.data,
            monthly_levels_csv=None,
            weekly_levels_csv=None,
            legacy_period_aggregation_enabled=False,
        ),
    )

    with pytest.raises(BacktestError, match="native Monthly and Weekly level sources are required"):
        run_simulation([], disabled_native)
