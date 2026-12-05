"""Tick-data readiness validator: schema, ordering and gap reporting."""

from __future__ import annotations

import json

import pytest

from xauusd_bot.tick_data import (
    TickDataError,
    parse_tick_timestamp,
    validate_tick_file,
    validate_tick_rows,
)


def row(stamp: str, bid: float, ask: float, instrument: str = "XAUUSD", source: str = "feed"):
    return {
        "timestamp": stamp,
        "bid": bid,
        "ask": ask,
        "instrument": instrument,
        "source": source,
    }


def test_a_clean_sequence_is_valid():
    report = validate_tick_rows(
        [
            row("2025-01-02T13:45:00.000Z", 100.00, 100.30),
            row("2025-01-02T13:45:00.250Z", 100.10, 100.40),
        ]
    )
    assert report.ok
    assert report.valid_rows == 2
    assert report.to_dict()["verdict"] == "VALID"
    assert report.sources == {"feed"}


def test_duplicates_and_out_of_order_rows_are_reported_not_repaired():
    report = validate_tick_rows(
        [
            row("2025-01-02T13:45:00.000Z", 100.00, 100.30),
            row("2025-01-02T13:45:00.000Z", 100.00, 100.30),
            row("2025-01-02T13:44:59.000Z", 99.90, 100.20),
        ]
    )
    assert report.duplicates == 1
    assert report.out_of_order == 1
    assert not report.ok


def test_crossed_quotes_and_wrong_instrument_are_rejected():
    report = validate_tick_rows(
        [
            row("2025-01-02T13:45:00.000Z", 100.30, 100.00, instrument="EURUSD"),
        ]
    )
    assert report.crossed_quotes == 1
    assert any("does not match" in error for error in report.errors)
    assert not report.ok


def test_a_timestamp_without_an_offset_is_invalid():
    with pytest.raises(TickDataError):
        parse_tick_timestamp("2025-01-02T13:45:00")
    assert parse_tick_timestamp("2025-01-02T13:45:00Z").isoformat().endswith("+00:00")


def test_gaps_above_the_threshold_are_listed():
    report = validate_tick_rows(
        [
            row("2025-01-02T13:45:00.000Z", 100.00, 100.30),
            row("2025-01-02T13:45:30.000Z", 100.00, 100.30),
        ],
        max_gap_seconds=5,
    )
    assert len(report.gaps) == 1
    assert report.gaps[0]["seconds"] == 30


def test_file_validation_reports_a_missing_schema(tmp_path):
    path = tmp_path / "ticks.csv"
    path.write_text("time,b,a\n", encoding="utf-8")
    report = validate_tick_file(path)
    assert not report.ok
    assert "missing required column" in report.errors[0]


def test_file_validation_streams_a_valid_file(tmp_path):
    path = tmp_path / "ticks.csv"
    path.write_text(
        "timestamp,bid,ask,instrument,source\n"
        "2025-01-02T13:45:00.000Z,100.00,100.30,XAUUSD,feed\n"
        "2025-01-02T13:45:00.500Z,100.05,100.35,XAUUSD,feed\n",
        encoding="utf-8",
    )
    report = validate_tick_file(path, max_gap_seconds=5)
    payload = report.to_dict()
    assert payload["verdict"] == "VALID"
    assert payload["rows"] == 2
    json.dumps(payload)  # the report must be serialisable for the CLI
