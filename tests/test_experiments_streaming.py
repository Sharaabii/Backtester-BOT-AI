"""Production Experiments replay a fresh streaming feed per evaluation."""

from __future__ import annotations

from xauusd_bot import backtest
from xauusd_bot.experiments import run_experiments
from xauusd_bot.streaming import CompletedCandleEvent, CsvReplayFeed

import pytest

from helpers import make_settings

HEADER = (
    "timestamp,bid_open,bid_high,bid_low,bid_close,bid_volume,"
    "ask_open,ask_high,ask_low,ask_close,ask_volume,spread_close"
)

#: One bar inside each protocol period, so every evaluation has data to replay.
STAMPS = (
    "2005-01-03T00:00:00+00:00",
    "2010-06-01T00:00:00+00:00",
    "2015-06-01T00:00:00+00:00",
    "2020-06-01T00:00:00+00:00",
)

COMBOS = {"tolerances": (20.0, 25.0)}


def write_feed(path):
    lines = [HEADER]
    for stamp in STAMPS:
        lines.append(
            f"{stamp},100.0,110.0,90.0,105.0,0,100.3,110.3,90.3,105.3,0,0.3"
        )
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def test_every_evaluation_gets_a_new_csv_feed(tmp_path, monkeypatch):
    path = write_feed(tmp_path / "feed.csv")
    created: list[CsvReplayFeed] = []

    def factory():
        feed = CsvReplayFeed(path)
        created.append(feed)
        return feed

    def forbidden(*_args, **_kwargs):
        raise AssertionError("production experiments must not use MemoryReplayFeed")

    monkeypatch.setattr(backtest, "MemoryReplayFeed", forbidden)
    payload = run_experiments(factory, make_settings(), **COMBOS)

    grid = payload["development_grid"]
    assert len(grid) == 2
    assert len(created) == len(grid), "exactly one fresh feed per evaluation"
    assert len({id(feed) for feed in created}) == len(created)

    # Every evaluation re-read the file from its first warm-up row: the row and
    # bar counters belong to that feed, so no evaluation inherited progress.
    for feed in created:
        # Reading stops at the window end: the boundary row's *open* may already
        # have been read, but its close is never requested.
        assert feed.bars_yielded <= feed.rows_read <= feed.bars_yielded + 1
        assert 0 < feed.bars_yielded <= len(STAMPS)
    assert len({feed.rows_read for feed in created}) == 1, (
        "each evaluation repeated the same window from the start, not cumulatively"
    )


def test_every_evaluation_builds_its_own_engine_state(tmp_path, monkeypatch):
    path = write_feed(tmp_path / "feed.csv")
    strategies: list[object] = []
    real = backtest.Strategy

    class CountingStrategy(real):
        def __init__(self, settings):
            strategies.append(self)
            super().__init__(settings)

    monkeypatch.setattr(backtest, "Strategy", CountingStrategy)
    payload = run_experiments(
        lambda: CsvReplayFeed(path), make_settings(), **COMBOS
    )

    assert len(payload["development_grid"]) == 2
    assert len(strategies) == 2
    assert len({id(strategy) for strategy in strategies}) == 2


def test_the_replay_never_receives_a_candle_list(tmp_path, monkeypatch):
    path = write_feed(tmp_path / "feed.csv")
    feeds: list[str] = []
    real = backtest.run_replay

    def spy(feed, settings, **kwargs):
        feeds.append(type(feed).__name__)
        return real(feed, settings, **kwargs)

    monkeypatch.setattr(backtest, "run_replay", spy)
    run_experiments(lambda: CsvReplayFeed(path), make_settings(), **COMBOS)

    assert feeds == ["CsvReplayFeed", "CsvReplayFeed"]


def test_library_candle_sequence_still_uses_the_memory_feed(tmp_path, monkeypatch):
    path = write_feed(tmp_path / "feed.csv")
    candles = [
        event.candle
        for event in CsvReplayFeed(path).events()
        if isinstance(event, CompletedCandleEvent)
    ]

    made: list[int] = []
    real = backtest.MemoryReplayFeed

    class CountingMemoryFeed(real):
        def __init__(self, values, **kwargs):
            made.append(1)
            super().__init__(values, **kwargs)

    monkeypatch.setattr(backtest, "MemoryReplayFeed", CountingMemoryFeed)
    payload = run_experiments(candles, make_settings(), **COMBOS)

    assert len(payload["development_grid"]) == 2
    assert len(made) == 2, "an explicit sequence is still replayed per evaluation"


def test_grid_varies_only_tolerance_and_keeps_automatic_rules(tmp_path):
    path = write_feed(tmp_path / "feed.csv")
    payload = run_experiments(
        lambda: CsvReplayFeed(path),
        make_settings(),
        tolerances=(20.0, 25.0, 30.0),
    )

    grid = payload["development_grid"]
    assert len(grid) == 3
    assert {row["confluence_tolerance_pips"] for row in grid} == {20.0, 25.0, 30.0}
    assert all(row["entry_selection"] == "automatic_first_touch" for row in grid)
    assert all(row["credit_consumption"] == "confluence_zone_same_direction" for row in grid)
    assert "confluence_entry_reference" not in grid[0]
    assert "line_credit_ownership" not in grid[0]
    assert payload["periods"]["development"] == ["2005-01-01", "2014-12-31"]
    assert payload["periods"]["validation"] == ["2015-01-01", "2019-12-31"]
    assert payload["periods"]["out_of_sample"] == ["2020-01-01", "2026-01-30"]


def test_grid_reports_unique_evaluations_and_no_legacy_axes(tmp_path):
    path = write_feed(tmp_path / "feed.csv")
    payload = run_experiments(
        lambda: CsvReplayFeed(path),
        make_settings(),
        tolerances=(20.0, 25.0, 30.0),
    )

    grid = payload["grid"]
    assert grid["active_dimensions"] == ["confluence_tolerance_pips"]
    assert grid["requested_combinations"] == 3
    assert grid["unique_evaluations"] == 3
    assert grid["duplicate_combinations_rejected"] == 0
    assert grid["ignored_legacy_axes"] == [
        "confluence_entry_reference",
        "line_credit_ownership",
    ]
    hashes = {row["effective_settings_sha256"] for row in payload["development_grid"]}
    assert len(hashes) == 3, "each unique parameter combination is evaluated once"
    assert all(len(value) == 64 for value in hashes)
    assert any("DEPRECATED" in note for note in payload["selection_notes"])


def test_duplicate_effective_settings_are_detected_before_ranking(tmp_path, monkeypatch):
    import pytest

    import xauusd_bot.experiments as experiments

    path = write_feed(tmp_path / "feed.csv")
    real = experiments.combo_settings
    calls = {"n": 0}

    def collapsing(base, tolerance):
        # Simulate an obsolete axis: two tolerances collapse onto one effective
        # configuration.  The grid must refuse to rank the pair twice.
        calls["n"] += 1
        return real(base, 25.0)

    monkeypatch.setattr(experiments, "combo_settings", collapsing)
    with pytest.raises(ValueError, match="duplicate effective settings"):
        run_experiments(
            lambda: CsvReplayFeed(path), make_settings(), tolerances=(20.0, 30.0)
        )
    assert calls["n"] >= 2


def test_experiments_reject_duplicate_tolerances_before_opening_feed():
    import pytest

    opened = []

    def factory():
        opened.append(True)
        return CsvReplayFeed("unused.csv")

    with pytest.raises(ValueError, match="duplicate confluence tolerance"):
        run_experiments(factory, make_settings(), tolerances=(25.0, 25.0))
    assert opened == []


@pytest.mark.parametrize("values", [(0.0,), (-1.0,), (float("nan"),), (float("inf"),), ()])
def test_experiments_reject_invalid_or_empty_tolerance_sets(values):
    import pytest

    with pytest.raises(ValueError):
        run_experiments(lambda: None, make_settings(), tolerances=values)


def test_experiments_reject_boolean_tolerance():
    import pytest

    with pytest.raises(ValueError, match="finite positive"):
        run_experiments(lambda: None, make_settings(), tolerances=(True,))
