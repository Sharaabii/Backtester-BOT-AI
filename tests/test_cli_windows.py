"""CLI date-window semantics and report-path generation."""

from __future__ import annotations

from argparse import Namespace
from datetime import datetime

import pytest

from xauusd_bot.config import ConfigError, load_settings
from xauusd_bot.main import (
    _last_completed_m15_close, _new_report_path, _parse_tolerances, _window,
)
from xauusd_bot.market_data import Candle


def _args(**overrides):
    values = {
        "period": None,
        "start": None,
        "end": None,
        "label": "",
    }
    values.update(overrides)
    return Namespace(**values)


def test_custom_date_only_end_is_inclusive_through_end_of_day():
    settings = load_settings("config/default.yaml")
    start, end, label = _window(
        _args(start="2025-02-01", end="2025-02-28"), settings
    )
    # User-entered dates are Tehran calendar time; the engine stores UTC.
    assert start == datetime(2025, 1, 31, 20, 30)
    assert end == datetime(2025, 2, 28, 20, 29, 59)
    assert label == "custom"


def test_explicit_naive_timestamp_is_interpreted_as_tehran_time():
    settings = load_settings("config/default.yaml")
    explicit = "2025-02-28T12:34:56"
    _start, end, _label = _window(
        _args(start="2025-02-01T08:00:00", end=explicit), settings
    )
    assert end == datetime(2025, 2, 28, 9, 4, 56)


def test_official_period_bounds_are_already_inclusive():
    settings = load_settings("config/default.yaml")
    _start, end, label = _window(_args(period="out_of_sample"), settings)
    assert end == datetime(2026, 1, 30, 20, 29, 59)
    assert label == "out_of_sample"


def test_invalid_iso_window_raises_config_error():
    settings = load_settings("config/default.yaml")
    with pytest.raises(ConfigError, match="ISO dates or ISO timestamps"):
        _window(_args(start="not-a-date", end="2025-02-28"), settings)


def test_new_report_path_uses_utc_stamp_and_does_not_create_directory(tmp_path):
    path = _new_report_path(tmp_path, "backtest")
    assert path.parent == tmp_path / "reports"
    assert path.name.startswith("backtest_")
    assert path.suffix == ".json"
    assert not path.parent.exists()


def test_cli_tolerance_parser_uses_default_grid_only_when_option_is_absent():
    from xauusd_bot.experiments import DEFAULT_TOLERANCES_PIPS

    assert _parse_tolerances(None) == DEFAULT_TOLERANCES_PIPS
    assert _parse_tolerances("20, 25,30") == (20.0, 25.0, 30.0)


@pytest.mark.parametrize("raw", ["", ",", "20,,25", "abc", "0", "-1", "nan", "inf", "20,20"])
def test_cli_tolerance_parser_rejects_malformed_or_duplicate_grid(raw):
    with pytest.raises(ConfigError):
        _parse_tolerances(raw)


def test_explicit_offset_timestamp_is_converted_to_utc_without_reinterpretation():
    settings = load_settings("config/default.yaml")
    _start, end, _label = _window(
        _args(start="2025-02-01T00:00:00+03:30", end="2025-02-01T00:00:00+03:30"),
        settings,
    )
    assert end == datetime(2025, 1, 31, 20, 30)


def test_candidate_market_price_uses_only_a_completed_m15_candle():
    candles = [
        Candle(datetime(2025, 2, 1, 10, 0), 100.0, 110.0, 90.0, 105.0),
        Candle(datetime(2025, 2, 1, 10, 15), 105.0, 115.0, 100.0, 112.0),
    ]

    assert _last_completed_m15_close(candles, datetime(2025, 2, 1, 10, 14, 59)) is None
    assert _last_completed_m15_close(candles, datetime(2025, 2, 1, 10, 15)) == 105.0
    assert _last_completed_m15_close(candles, datetime(2025, 2, 1, 10, 30)) == 112.0
