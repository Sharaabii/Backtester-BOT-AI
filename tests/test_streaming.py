"""Streaming replay: single-pass feed, incremental aggregation, data integrity."""

from __future__ import annotations

from dataclasses import fields
from datetime import datetime, timedelta

import pytest

from helpers import make_settings
from xauusd_bot.backtest import run_simulation
from xauusd_bot.market_data import Candle, Timeframe, aggregate, period_label
from xauusd_bot.state import BotState
from xauusd_bot.strategy import Strategy
from xauusd_bot.streaming import (
    BarOpenEvent,
    CompletedCandleEvent,
    CsvReplayFeed,
    IncrementalPeriodAggregator,
    MemoryReplayFeed,
    ReplayDataError,
)

SPREAD = 0.30
HEADER = (
    "timestamp,bid_open,bid_high,bid_low,bid_close,bid_volume,"
    "ask_open,ask_high,ask_low,ask_close,ask_volume,spread_close"
)


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


def rows_2025() -> list[tuple[datetime, float, float, float, float]]:
    """Valid Bid/Ask rows that produce one April cycle and a May fill/exit.

    April Monthly range 100..180 (nine lines, step 10).  Weekly weeks used as
    reference stay inside 141..148, so no Weekly line is within the 5-pip
    tolerance of a Monthly line and the April cycle trades standalone Monthly.
    """
    return [
        (datetime(2025, 4, 1), 150, 160, 145, 155),
        (datetime(2025, 4, 2), 155, 180, 150, 170),
        (datetime(2025, 4, 3), 170, 170, 100, 110),
        (datetime(2025, 4, 4), 110, 160, 110, 150),
        (datetime(2025, 4, 7), 145, 148, 141, 145),
        (datetime(2025, 4, 14), 145, 147, 142, 145),
        (datetime(2025, 4, 21), 145, 146, 143, 145),
        (datetime(2025, 4, 28), 145, 148, 141, 145),
        (datetime(2025, 5, 1), 105, 106, 99, 100),
        (datetime(2025, 5, 2), 100, 117, 99, 116),
    ]


def write_csv(path, rows, *, instrument=None) -> str:
    lines = [HEADER]
    for stamp, open_, high, low, close in rows:
        lines.append(
            f"{stamp.isoformat()}+00:00,{open_},{high},{low},{close},0,"
            f"{open_ + SPREAD},{high + SPREAD},{low + SPREAD},{close + SPREAD},0,{SPREAD}"
        )
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return str(path)


def candles_from_rows(rows) -> list[Candle]:
    return [Candle(stamp, open_, high, low, close) for stamp, open_, high, low, close in rows]


# ---------------------------------------------------------------------------
# A. Streaming isolation
# ---------------------------------------------------------------------------


def test_csv_feed_reads_exactly_one_row_at_a_time(tmp_path):
    path = write_csv(tmp_path / "feed.csv", rows_2025())
    feed = CsvReplayFeed(path)
    stream = feed.events()

    opening = next(stream)
    assert isinstance(opening, BarOpenEvent)
    assert feed.rows_read == 1, "the feed must not read ahead"

    completed = next(stream)
    assert isinstance(completed, CompletedCandleEvent)
    assert feed.rows_read == 1, "the next row may only be read after the close"

    following = next(stream)
    assert isinstance(following, BarOpenEvent)
    assert feed.rows_read == 2
    assert following.open_time > opening.open_time


def test_bar_open_event_exposes_no_intrabar_prices(tmp_path):
    feed = CsvReplayFeed(write_csv(tmp_path / "feed.csv", rows_2025()))
    opening = next(feed.events())
    assert {field.name for field in fields(BarOpenEvent)} == {
        "open_time",
        "bid_open",
        "ask_open",
        "instrument",
        "is_bid_ask",
        "row_number",
    }
    for forbidden in ("high", "low", "close", "candle", "next", "future"):
        assert not hasattr(opening, forbidden)
    assert opening.open_price == opening.bid_open


def test_feed_exposes_no_history_or_random_access(tmp_path):
    feed = CsvReplayFeed(write_csv(tmp_path / "feed.csv", rows_2025()))
    for forbidden in ("candles", "future_candles", "peek", "next_candle", "__getitem__", "data"):
        assert not hasattr(feed, forbidden)
    assert not isinstance(feed, (list, tuple))


def test_completed_candle_follows_its_own_open_event(tmp_path):
    feed = CsvReplayFeed(write_csv(tmp_path / "feed.csv", rows_2025()))
    events = list(feed.events())
    assert len(events) == 2 * len(rows_2025())
    for index in range(0, len(events), 2):
        opening, completed = events[index], events[index + 1]
        assert isinstance(opening, BarOpenEvent)
        assert isinstance(completed, CompletedCandleEvent)
        assert completed.open_time == opening.open_time
        assert completed.close_time == opening.open_time + timedelta(minutes=15)


def test_strategy_receives_only_levels_time_state_and_price(tmp_path, monkeypatch):
    seen: list[tuple[str, ...]] = []
    original = Strategy.evaluate_levels

    def spy(self, monthly, weekly, as_of, state, market_price=None):
        seen.append(
            (
                type(monthly).__name__,
                type(weekly).__name__,
                type(as_of).__name__,
                type(state).__name__,
                type(market_price).__name__,
            )
        )
        return original(self, monthly, weekly, as_of, state, market_price)

    monkeypatch.setattr(Strategy, "evaluate_levels", spy)
    run_simulation(CsvReplayFeed(write_csv(tmp_path / "feed.csv", rows_2025())), make_settings())

    assert seen, "the strategy must be evaluated at least once"
    for record in seen:
        assert record == ("LevelSet", "LevelSet", "datetime", "BotState", "float")
        assert "Feed" not in "".join(record)
        assert "list" not in record and "Candle" not in "".join(record)


def test_two_replays_are_independent_and_identical(tmp_path):
    path = write_csv(tmp_path / "feed.csv", rows_2025())
    first = run_simulation(CsvReplayFeed(path), make_settings())
    second = run_simulation(CsvReplayFeed(path), make_settings())
    assert first.to_dict()["cycles"] == second.to_dict()["cycles"]
    assert first.to_dict()["order_events"] == second.to_dict()["order_events"]
    assert first.to_dict()["trades"] == second.to_dict()["trades"]


# ---------------------------------------------------------------------------
# B. Incremental Monthly/Weekly aggregation
# ---------------------------------------------------------------------------


def _advance(aggregator, rows):
    """Feed rows the way the engine does: advance the clock, then add the bar."""
    published: dict[str, object] = {}
    for candle in candles_from_rows(rows):
        aggregator.advance_to(candle.open_time)
        if aggregator.monthly is not None:
            published[f"M:{aggregator.monthly.period}"] = aggregator.monthly
        if aggregator.weekly is not None:
            published[f"W:{aggregator.weekly.period}"] = aggregator.weekly
        aggregator.add(candle)
    return published


def test_incomplete_month_is_never_published():
    aggregator = IncrementalPeriodAggregator("XAUUSD")
    for candle in candles_from_rows([r for r in rows_2025() if r[0].month == 4]):
        aggregator.advance_to(candle.open_time)
        assert aggregator.monthly is None, "April is still forming"
        aggregator.add(candle)
    assert aggregator.published_count["MONTHLY"] == 0


def test_incomplete_week_is_never_published():
    aggregator = IncrementalPeriodAggregator("XAUUSD")
    # 2025-05-01 is a Thursday: its week closes on Monday 2025-05-05.
    for candle in candles_from_rows(
        [r for r in rows_2025() if r[0] <= datetime(2025, 5, 2)]
    ):
        aggregator.advance_to(candle.open_time)
        if aggregator.weekly is not None:
            assert aggregator.weekly.period != "2025-W18", "W18 is still forming"
        aggregator.add(candle)


def test_month_becomes_available_exactly_at_its_period_end():
    aggregator = IncrementalPeriodAggregator("XAUUSD")
    _advance(aggregator, [r for r in rows_2025() if r[0].month == 4])
    assert aggregator.monthly is None

    aggregator.advance_to(datetime(2025, 5, 1))
    assert aggregator.monthly is not None
    assert aggregator.monthly.period == "2025-04"
    assert aggregator.monthly.candle.high == 180
    assert aggregator.monthly.candle.low == 100


def test_week_becomes_available_exactly_at_its_period_end():
    aggregator = IncrementalPeriodAggregator("XAUUSD")
    for candle in candles_from_rows(
        [row for row in rows_2025() if row[0] < datetime(2025, 4, 21)]
    ):
        aggregator.advance_to(candle.open_time)
        aggregator.add(candle)

    # 2025-W16 spans Mon 2025-04-14 .. Sun 2025-04-20 and closes at 00:00 on the
    # 21st, so one minute earlier only W15 may be visible.
    aggregator.advance_to(datetime(2025, 4, 20, 23, 45))
    assert aggregator.weekly is not None
    assert aggregator.weekly.period == "2025-W15"

    aggregator.advance_to(datetime(2025, 4, 21))
    assert aggregator.weekly.period == "2025-W16"


def test_leading_partial_month_is_excluded():
    aggregator = IncrementalPeriodAggregator("XAUUSD")
    # The dataset starts on 2025-04-02, so April is provably incomplete.
    partial = [r for r in rows_2025() if r[0] != datetime(2025, 4, 1)]
    _advance(aggregator, partial)
    aggregator.advance_to(datetime(2025, 5, 1))
    assert aggregator.monthly is None
    assert aggregator.excluded_partial["MONTHLY"] == 1


def test_leading_partial_week_is_excluded():
    aggregator = IncrementalPeriodAggregator("XAUUSD")
    # 2025-04-01 is a Tuesday, so the first week bucket is partial.
    _advance(aggregator, [r for r in rows_2025() if r[0] <= datetime(2025, 4, 4)])
    aggregator.advance_to(datetime(2025, 4, 7))
    assert aggregator.excluded_partial["WEEKLY"] == 1
    assert aggregator.weekly is None


def test_incremental_levels_match_whole_history_aggregation():
    rows = rows_2025()
    aggregator = IncrementalPeriodAggregator("XAUUSD")
    published = _advance(aggregator, rows)

    for candle in aggregate(candles_from_rows(rows), Timeframe.MONTHLY):
        period = period_label(Timeframe.MONTHLY, candle.open_time)
        level_set = published.get(f"M:{period}")
        if level_set is None:
            continue
        assert level_set.candle.high == candle.high
        assert level_set.candle.low == candle.low
        assert level_set.levels[0].price == candle.low
        assert level_set.levels[-1].price == candle.high

    for candle in aggregate(candles_from_rows(rows), Timeframe.WEEKLY):
        period = period_label(Timeframe.WEEKLY, candle.open_time)
        level_set = published.get(f"W:{period}")
        if level_set is None:
            continue
        assert level_set.candle.high == candle.high
        assert level_set.candle.low == candle.low


def test_future_rows_cannot_change_an_earlier_level_set():
    base = rows_2025()
    poisoned = list(base) + [
        (datetime(2025, 7, 1), 9000, 9500, 8800, 9200),
        (datetime(2025, 7, 2), 9200, 9900, 9000, 9800),
    ]

    def published_april(rows):
        aggregator = IncrementalPeriodAggregator("XAUUSD")
        for candle in candles_from_rows(rows):
            aggregator.advance_to(candle.open_time)
            aggregator.add(candle)
        aggregator.advance_to(datetime(2025, 7, 3))
        return aggregator.monthly

    clean = published_april(base)
    contaminated = published_april(poisoned)
    assert clean is not None
    assert [level.price for level in clean.levels] == [
        level.price for level in contaminated.levels
    ]


def test_bars_before_the_requested_start_are_warmup_only():
    result = run_simulation(
        candles_from_rows(rows_2025()),
        make_settings(),
        start=datetime(2025, 5, 1),
    )
    assert result.metrics["warmup_bars"] == 8
    assert result.metrics["replay"]["warmup_bars"] == 8
    assert all(cycle["as_of"] >= "2025-05-01" for cycle in result.cycles)
    assert all(event["time"] >= "2025-05-01 00:00:00" for event in result.order_events)


# ---------------------------------------------------------------------------
# G. Data integrity
# ---------------------------------------------------------------------------


def _feed(path, rows):
    return CsvReplayFeed(write_csv(path, rows))


def test_duplicate_timestamps_are_rejected(tmp_path):
    rows = rows_2025()
    rows.insert(3, rows[2])
    with pytest.raises(ReplayDataError, match="duplicate"):
        list(_feed(tmp_path / "dup.csv", rows).events())


def test_backwards_timestamps_are_rejected(tmp_path):
    rows = rows_2025()
    rows[2], rows[3] = rows[3], rows[2]
    with pytest.raises(ReplayDataError, match="backwards"):
        list(_feed(tmp_path / "back.csv", rows).events())


def test_high_below_open_is_rejected(tmp_path):
    rows = list(rows_2025())
    rows[1] = (rows[1][0], 155, 140, 130, 145)
    with pytest.raises(ReplayDataError, match="high"):
        list(_feed(tmp_path / "ohlc.csv", rows).events())


def test_low_above_close_is_rejected(tmp_path):
    rows = list(rows_2025())
    rows[1] = (rows[1][0], 155, 180, 160, 150)
    with pytest.raises(ReplayDataError, match="low"):
        list(_feed(tmp_path / "ohlc2.csv", rows).events())


def test_off_grid_timestamp_is_rejected(tmp_path):
    rows = list(rows_2025())
    rows[1] = (datetime(2025, 4, 2, 0, 3), 155, 180, 150, 170)
    with pytest.raises(ReplayDataError, match="grid"):
        list(_feed(tmp_path / "grid.csv", rows).events())


def test_utc_offsets_are_normalised(tmp_path):
    path = tmp_path / "tz.csv"
    path.write_text(
        HEADER
        + "\n2025-04-01T02:00:00+02:00,1,2,1,1,0,1.3,2.3,1.3,1.3,0,0.3"
        + "\n2025-04-01T00:15:00+00:00,1,2,1,1,0,1.3,2.3,1.3,1.3,0,0.3\n",
        encoding="utf-8",
    )
    events = list(CsvReplayFeed(str(path)).events())
    assert events[0].open_time == datetime(2025, 4, 1, 0, 0)
    assert events[2].open_time == datetime(2025, 4, 1, 0, 15)


def test_gaps_are_preserved_and_no_bar_is_invented(tmp_path):
    rows = [
        (datetime(2025, 4, 1, 0, 0), 1, 2, 1, 1.5),
        (datetime(2025, 4, 1, 0, 30), 1, 2, 1, 1.5),
    ]
    feed = CsvReplayFeed(write_csv(tmp_path / "gap.csv", rows))
    events = list(feed.events())
    assert len(events) == 4
    assert [e.open_time for e in events if isinstance(e, BarOpenEvent)] == [
        datetime(2025, 4, 1, 0, 0),
        datetime(2025, 4, 1, 0, 30),
    ]


def test_replay_bar_count_reflects_only_existing_rows(tmp_path):
    rows = rows_2025()
    result = run_simulation(CsvReplayFeed(write_csv(tmp_path / "count.csv", rows)), make_settings())
    assert result.bars == len(rows)
