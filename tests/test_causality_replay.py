"""Causal-invariance tests run through the production streaming engine.

Future-suffix poisoning, prefix invariance and same-candle order activation are
checked end to end: the CSV feed, the incremental aggregator, the strategy, the
broker and the recorded audit trail.
"""

from __future__ import annotations

import json
from datetime import datetime

from helpers import make_settings
from xauusd_bot.backtest import run_simulation
from xauusd_bot.streaming import CsvReplayFeed

SPREAD = 0.30
HEADER = (
    "timestamp,bid_open,bid_high,bid_low,bid_close,bid_volume,"
    "ask_open,ask_high,ask_low,ask_close,ask_volume,spread_close"
)


def dataset() -> list[tuple[datetime, float, float, float, float]]:
    """Two cycles: April (100..180) and May; a May fill exits on 2025-05-02."""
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
        (datetime(2025, 5, 5), 116, 120, 112, 118),
        (datetime(2025, 5, 6), 118, 125, 117, 124),
    ]


def write(path, rows) -> str:
    lines = [HEADER]
    for stamp, open_, high, low, close in rows:
        lines.append(
            f"{stamp.isoformat()}+00:00,{open_},{high},{low},{close},0,"
            f"{open_ + SPREAD},{high + SPREAD},{low + SPREAD},{close + SPREAD},0,{SPREAD}"
        )
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return str(path)


def poisoned(rows, cutoff: datetime):
    """Extreme but schema-valid rows for everything strictly after ``cutoff``."""
    out = []
    for stamp, open_, high, low, close in rows:
        if stamp <= cutoff:
            out.append((stamp, open_, high, low, close))
        else:
            out.append((stamp, close * 3, close * 3 + 250, close * 3 - 250, close * 3))
    return out


def through(result, cutoff: str) -> dict[str, object]:
    return {
        "cycles": [c for c in result.cycles if c["as_of"] <= cutoff],
        "evaluations": [e for e in result.evaluations if e["as_of"] <= cutoff],
        "order_events": [
            e
            for e in result.order_events
            if e["time"] <= cutoff and e.get("reason") != "END_OF_DATA"
        ],
        "trades": [
            t.to_dict()
            for t in result.trades
            if t.exit_time.isoformat(sep=" ") <= cutoff
            and t.exit_reason != "END_OF_DATA"
        ],
    }


def signatures(block: dict[str, object]) -> dict[str, str]:
    return {key: json.dumps(value, sort_keys=True, default=str) for key, value in block.items()}


# ---------------------------------------------------------------------------
# C. Future-suffix poisoning
# ---------------------------------------------------------------------------


def test_future_suffix_poisoning_leaves_every_decision_unchanged(tmp_path):
    rows = dataset()
    cutoff = datetime(2025, 5, 2)
    clean = run_simulation(CsvReplayFeed(write(tmp_path / "a.csv", rows)), make_settings())
    dirty = run_simulation(
        CsvReplayFeed(write(tmp_path / "b.csv", poisoned(rows, cutoff))), make_settings()
    )

    clean_block = signatures(through(clean, "2025-05-02 00:00:00"))
    dirty_block = signatures(through(dirty, "2025-05-02 00:00:00"))
    assert clean_block == dirty_block
    # The comparison is not vacuous: decisions really were recorded.
    assert len(clean.cycles) >= 1
    assert any(e["action"] == "PLACED" for e in clean.order_events)


def test_suffix_poisoning_at_a_weekly_boundary(tmp_path):
    rows = dataset()
    cutoff = datetime(2025, 5, 5)  # Monday 00:00 - a weekly boundary
    clean = run_simulation(CsvReplayFeed(write(tmp_path / "c.csv", rows)), make_settings())
    dirty = run_simulation(
        CsvReplayFeed(write(tmp_path / "d.csv", poisoned(rows, cutoff))), make_settings()
    )
    assert signatures(through(clean, "2025-05-05 00:00:00")) == signatures(
        through(dirty, "2025-05-05 00:00:00")
    )


def test_suffix_poisoning_at_a_monthly_boundary(tmp_path):
    rows = dataset()
    cutoff = datetime(2025, 5, 1)  # the first April bar after the month closed
    clean = run_simulation(CsvReplayFeed(write(tmp_path / "e.csv", rows)), make_settings())
    dirty = run_simulation(
        CsvReplayFeed(write(tmp_path / "f.csv", poisoned(rows, cutoff))), make_settings()
    )
    assert signatures(through(clean, "2025-05-01 00:00:00")) == signatures(
        through(dirty, "2025-05-01 00:00:00")
    )


# ---------------------------------------------------------------------------
# D. Prefix invariance
# ---------------------------------------------------------------------------


def test_prefix_invariance_before_the_cutoff(tmp_path):
    rows = dataset()
    cutoff = datetime(2025, 5, 2)
    stamp = cutoff.isoformat(sep=" ")
    full = run_simulation(CsvReplayFeed(write(tmp_path / "full.csv", rows)), make_settings())
    prefix_rows = [row for row in rows if row[0] < cutoff]
    prefix = run_simulation(
        CsvReplayFeed(write(tmp_path / "prefix.csv", prefix_rows)), make_settings()
    )

    def strictly_before(result) -> dict[str, object]:
        # The prefix run ends at the cutoff, so its own END_OF_DATA flatten is a
        # terminal artefact; nothing that genuinely happened before the cutoff
        # is excluded.
        return {
            "cycles": [c for c in result.cycles if c["as_of"] < stamp],
            "evaluations": [e for e in result.evaluations if e["as_of"] < stamp],
            "order_events": [
                e
                for e in result.order_events
                if e["time"] < stamp and e.get("reason") != "END_OF_DATA"
            ],
            "trades": [
                t.to_dict()
                for t in result.trades
                if t.exit_time.isoformat(sep=" ") < stamp
                and t.exit_reason != "END_OF_DATA"
            ],
        }

    left, right = strictly_before(full), strictly_before(prefix)
    assert left["cycles"], "the comparison must not be vacuous"
    for key in left:
        assert json.dumps(left[key], sort_keys=True, default=str) == json.dumps(
            right[key], sort_keys=True, default=str
        ), key


# ---------------------------------------------------------------------------
# E. Same-candle order activation
# ---------------------------------------------------------------------------


def test_new_order_may_fill_in_the_candle_that_placed_it(tmp_path):
    result = run_simulation(
        CsvReplayFeed(write(tmp_path / "same.csv", dataset())), make_settings()
    )
    placed = {
        event["order_id"]: event["time"]
        for event in result.order_events
        if event["action"] == "PLACED"
    }
    fills = [event for event in result.order_events if event["action"] == "FILLED"]
    assert fills, "the fixture must fill the May 1 limit"
    assert any(placed.get(fill["order_id"]) == fill["time"] for fill in fills)


def test_placement_is_never_marketable_at_the_placement_instant(tmp_path):
    result = run_simulation(
        CsvReplayFeed(write(tmp_path / "side.csv", dataset())), make_settings()
    )
    placed = [event for event in result.order_events if event["action"] == "PLACED"]
    assert placed
    for event in placed:
        if event["side"] == "BUY":
            assert event["price"] < event["market_price"]
        else:
            assert event["price"] > event["market_price"]


def test_same_candle_fill_never_uses_a_pre_placement_gap_price(tmp_path):
    result = run_simulation(
        CsvReplayFeed(write(tmp_path / "gap.csv", dataset())), make_settings()
    )
    placed = {
        event["order_id"]: event["time"]
        for event in result.order_events
        if event["action"] == "PLACED"
    }
    for fill in (e for e in result.order_events if e["action"] == "FILLED"):
        if placed.get(fill["order_id"]) == fill["time"]:
            assert fill["gap"] is False
            assert fill["price"] == fill["requested_price"]


def test_existing_pending_orders_keep_normal_execution_rules(tmp_path):
    """An order placed at the April cycle still fills on any later eligible bar."""
    result = run_simulation(
        CsvReplayFeed(write(tmp_path / "later.csv", dataset())), make_settings()
    )
    fills = [event for event in result.order_events if event["action"] == "FILLED"]
    assert any(fill["time"] == "2025-05-01 00:00:00" for fill in fills)
