"""Two-stage CSV parsing: at bar open only the timestamp and the opens exist."""

from __future__ import annotations

from datetime import datetime

import pytest

import xauusd_bot.streaming as streaming
from helpers import make_settings
from xauusd_bot.backtest import run_simulation
from xauusd_bot.streaming import (
    BarOpenEvent,
    CompletedCandleEvent,
    CsvReplayFeed,
    ReplayDataError,
)
from xauusd_bot.strategy import Strategy

SPREAD = 0.30
HEADER = (
    "timestamp,bid_open,bid_high,bid_low,bid_close,bid_volume,"
    "ask_open,ask_high,ask_low,ask_close,ask_volume,spread_close"
)

#: Enough weeks for a Weekly reference period to publish and May for the April
#: Monthly one, so the strategy really is evaluated during the replay.
ROWS = [
    (datetime(2025, 4, 1), 150.0, 160.0, 145.0, 155.0),
    (datetime(2025, 4, 2), 155.0, 180.0, 150.0, 170.0),
    (datetime(2025, 4, 3), 170.0, 170.0, 100.0, 110.0),
    (datetime(2025, 4, 4), 110.0, 160.0, 110.0, 150.0),
    (datetime(2025, 4, 7), 145.0, 148.0, 141.0, 145.0),
    (datetime(2025, 4, 14), 145.0, 147.0, 142.0, 145.0),
    (datetime(2025, 4, 21), 145.0, 146.0, 143.0, 145.0),
    (datetime(2025, 4, 28), 145.0, 148.0, 141.0, 145.0),
    (datetime(2025, 5, 1), 105.0, 106.0, 99.0, 100.0),
    (datetime(2025, 5, 2), 100.0, 117.0, 99.0, 116.0),
]


def write_csv(path, rows=ROWS) -> str:
    lines = [HEADER]
    for stamp, open_, high, low, close in rows:
        lines.append(
            f"{stamp.isoformat()}+00:00,{open_},{high},{low},{close},0,"
            f"{open_ + SPREAD},{high + SPREAD},{low + SPREAD},{close + SPREAD},0,{SPREAD}"
        )
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return str(path)


def _spy_on_close(monkeypatch):
    """Record the open time of every candle the close stage actually built."""
    built: list[datetime] = []
    real = streaming.CsvReplayFeed._parse_close

    def spy(self, head, values, row_number):
        built.append(head.open_time)
        return real(self, head, values, row_number)

    monkeypatch.setattr(streaming.CsvReplayFeed, "_parse_close", spy)
    return built


# ---------------------------------------------------------------------------
# Parsing happens in two stages
# ---------------------------------------------------------------------------


def test_open_stage_converts_only_the_opening_quotes(tmp_path, monkeypatch):
    converted: list[str] = []
    real = streaming._number

    def spy(text: str) -> float:
        converted.append(text)
        return real(text)

    monkeypatch.setattr(streaming, "_number", spy)
    stream = CsvReplayFeed(write_csv(tmp_path / "staged.csv")).events()

    opening = next(stream)
    assert isinstance(opening, BarOpenEvent)
    assert converted == ["150.0", "150.3"], (
        "only bid_open and ask_open may be converted before the bar opens"
    )
    assert (opening.bid_open, opening.ask_open) == (150.0, 150.3)


def test_no_completed_candle_exists_while_the_bar_open_is_processed(
    tmp_path, monkeypatch
):
    built = _spy_on_close(monkeypatch)
    feed = CsvReplayFeed(write_csv(tmp_path / "staged.csv"))
    stream = feed.events()

    assert isinstance(next(stream), BarOpenEvent)
    assert built == [], "a complete candle must not exist during bar-open processing"
    assert feed.rows_read == 1
    assert feed.closes_parsed == 0

    assert isinstance(next(stream), CompletedCandleEvent)
    assert built == [ROWS[0][0]]
    assert feed.closes_parsed == 1
    assert feed.rows_read == 1, "the next row is not read before this close is delivered"

    assert isinstance(next(stream), BarOpenEvent)
    assert feed.rows_read == 2


def test_completed_candle_carries_the_exact_row_values(tmp_path):
    events = list(CsvReplayFeed(write_csv(tmp_path / "staged.csv")).events())
    candle = events[1].candle
    stamp, open_, high, low, close = ROWS[0]

    assert events[1].open_time == stamp
    assert events[1].close_time == datetime(2025, 4, 1, 0, 15)
    assert (candle.bid_open, candle.bid_high, candle.bid_low, candle.bid_close) == (
        open_,
        high,
        low,
        close,
    )
    assert (candle.ask_open, candle.ask_high, candle.ask_low, candle.ask_close) == (
        open_ + SPREAD,
        high + SPREAD,
        low + SPREAD,
        close + SPREAD,
    )
    assert candle.spread_close == SPREAD


def test_strategy_is_never_handed_its_own_bar(tmp_path, monkeypatch):
    built = _spy_on_close(monkeypatch)

    seen: list[tuple[datetime, tuple[datetime, ...]]] = []
    original = Strategy.evaluate_levels

    def strategy_spy(self, monthly, weekly, as_of, state, market_price=None):
        seen.append((as_of, tuple(built)))
        return original(self, monthly, weekly, as_of, state, market_price)

    monkeypatch.setattr(Strategy, "evaluate_levels", strategy_spy)
    run_simulation(CsvReplayFeed(write_csv(tmp_path / "staged.csv")), make_settings())

    assert seen, "the strategy must be evaluated during the replay"
    for as_of, parsed in seen:
        assert parsed, "the earlier bars must already be complete"
        assert max(parsed) < as_of, (
            "the evaluation at T must not be able to see the candle of [T, T+15m)"
        )
        assert as_of not in parsed


# ---------------------------------------------------------------------------
# The failure stage depends on which field is invalid
# ---------------------------------------------------------------------------


def test_malformed_open_fails_at_the_open_stage(tmp_path, monkeypatch):
    built = _spy_on_close(monkeypatch)
    path = tmp_path / "bad_open.csv"
    path.write_text(
        HEADER
        + "\n2025-04-01T00:00:00+00:00,abc,2,1,1,0,1.3,2.3,1.3,1.3,0,0.3\n",
        encoding="utf-8",
    )

    with pytest.raises(ReplayDataError) as caught:
        next(CsvReplayFeed(str(path)).events())

    message = str(caught.value)
    assert "bad_open.csv:2" in message
    assert "bid_open" in message and "abc" in message
    assert built == [], "the row must fail before any candle is constructed"


def test_invalid_timestamp_fails_at_the_open_stage(tmp_path):
    path = tmp_path / "bad_stamp.csv"
    path.write_text(
        HEADER + "\nnot-a-time,1,2,1,1,0,1.3,2.3,1.3,1.3,0,0.3\n", encoding="utf-8"
    )

    with pytest.raises(ReplayDataError) as caught:
        next(CsvReplayFeed(str(path)).events())

    message = str(caught.value)
    assert "bad_stamp.csv:2" in message
    assert "timestamp" in message and "not-a-time" in message


def test_malformed_high_fails_only_at_the_close_stage(tmp_path):
    path = tmp_path / "bad_high.csv"
    path.write_text(
        HEADER
        + "\n2025-04-01T00:00:00+00:00,1,oops,1,1,0,1.3,2.3,1.3,1.3,0,0.3\n",
        encoding="utf-8",
    )
    stream = CsvReplayFeed(str(path)).events()

    opening = next(stream)
    assert isinstance(opening, BarOpenEvent), "the open stage must still succeed"

    with pytest.raises(ReplayDataError) as caught:
        next(stream)
    message = str(caught.value)
    assert "bad_high.csv:2" in message
    assert "2025-04-01 00:00:00" in message and "oops" in message


def test_invalid_ohlc_structure_fails_at_the_close_stage(tmp_path):
    path = tmp_path / "bad_ohlc.csv"
    path.write_text(
        HEADER
        + "\n2025-04-01T00:00:00+00:00,150,140,130,145,0,150.3,140.3,130.3,145.3,0,0.3\n",
        encoding="utf-8",
    )
    stream = CsvReplayFeed(str(path)).events()

    assert isinstance(next(stream), BarOpenEvent)
    with pytest.raises(ReplayDataError, match="high"):
        next(stream)
