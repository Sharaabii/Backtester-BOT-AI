from __future__ import annotations

import json
from datetime import datetime
from dataclasses import replace
from pathlib import Path

import pytest

from helpers import backtest_candles, make_settings
from xauusd_bot.broker import PaperBroker
from xauusd_bot.config import ConfigError, settings_from_dict, validate_settings
from xauusd_bot.market_data import Candle
from xauusd_bot.orders import PendingOrder
from xauusd_bot.webui.broker_profile import (
    DEFAULT_BROKER_PROFILE,
    BrokerProfileStore,
    apply_broker_profile,
    validate_broker_profile,
)
from xauusd_bot.backtest import _missed_session_flat_date, _session_flat_window, run_simulation
from xauusd_bot.research_governance import append_oos_exposure, build_run_provenance, read_oos_exposures


def test_default_broker_profile_is_explicitly_hypothetical():
    profile = validate_broker_profile(DEFAULT_BROKER_PROFILE)
    assert profile["profile_status"] == "HYPOTHETICAL_NOT_BROKER_VERIFIED"
    assert profile["simulation_only"] is True
    assert profile["account"]["contract_size_oz_per_lot"] == 100.0
    assert profile["session"]["enabled"] is True
    assert profile["costs"]["commission_round_turn_per_lot"] is None
    assert profile["costs"]["swap_long_per_lot_per_night"] is None


def test_broker_profile_store_round_trips_without_touching_yaml(tmp_path: Path):
    path = tmp_path / "state" / "broker_simulation_profile.json"
    store = BrokerProfileStore(path)
    first = store.load()
    assert not path.exists(), "loading defaults must not persist an unapproved profile"
    saved = store.save(first)
    loaded = store.load()
    assert loaded == saved
    data = json.loads(path.read_text(encoding="utf-8"))
    assert data["simulation_only"] is True


def test_invalid_profile_rejects_unknown_tz_bad_buffer_and_disabled_pending_cancel():
    profile = validate_broker_profile(DEFAULT_BROKER_PROFILE)
    broken = json.loads(json.dumps(profile))
    broken["session"]["timezone"] = "Not/A_Timezone"
    with pytest.raises(ValueError, match="timezone"):
        validate_broker_profile(broken)

    broken = json.loads(json.dumps(profile))
    broken["session"]["enabled"] = False
    with pytest.raises(ValueError, match="cannot be disabled"):
        validate_broker_profile(broken)

    broken = json.loads(json.dumps(profile))
    broken["session"]["close_days"] = [0, 1, 2, 4]
    with pytest.raises(ValueError, match="every weekday"):
        validate_broker_profile(broken)

    broken = json.loads(json.dumps(profile))
    broken["session"]["close_time"] = "17:05"
    with pytest.raises(ValueError, match="M15 grid"):
        validate_broker_profile(broken)

    broken = json.loads(json.dumps(profile))
    broken["session"]["flat_buffer_minutes"] = 10
    with pytest.raises(ValueError, match="multiple of 15"):
        validate_broker_profile(broken)

    broken = json.loads(json.dumps(profile))
    broken["session"]["cancel_pending_before_close"] = False
    with pytest.raises(ValueError, match="must remain enabled"):
        validate_broker_profile(broken)


def test_apply_profile_is_per_run_and_enforces_flat_schedule():
    settings = make_settings()
    profile = validate_broker_profile(DEFAULT_BROKER_PROFILE)
    updated = apply_broker_profile(settings, profile)
    assert settings.execution.eod_close_enabled is False
    assert updated.execution.eod_close_enabled is True
    assert updated.execution.broker_server_timezone == "America/New_York"
    assert updated.execution.broker_server_close_time == "17:00"
    assert updated.execution.eod_close_buffer_minutes == 15
    assert updated.execution.rollover_days == (0, 1, 2, 3, 4)
    assert updated.backtest.overnight_rule == "enforced"
    assert updated.account.leverage == 100.0
    assert updated.account.contract_size == 100.0
    assert updated.costs.swap_long_per_lot_per_night is None


def test_settings_parser_reads_currency_and_leverage():
    settings = settings_from_dict(
        {
            "account": {"currency": "USD", "leverage": 200, "contract_size": 100},
            "strategy": {"confluence_tolerance_pips": 25},
            "data": {"legacy_period_aggregation_enabled": True},
        }
    )
    assert settings.account.currency == "USD"
    assert settings.account.leverage == 200.0


def test_flat_window_uses_dst_aware_profile_and_m15_aligned_buffer():
    settings = make_settings(
        execution={
            "eod_close_enabled": True,
            "broker_server_timezone": "America/New_York",
            "broker_server_close_time": "17:00",
            "eod_close_buffer_minutes": 15,
            "eod_close_days": (0, 1, 2, 3, 4),
            "cancel_pending_at_eod": True,
        },
        backtest={"overnight_rule": "enforced"},
    )
    # Winter: 16:45 EST = 21:45 UTC.
    assert _session_flat_window(settings, datetime(2025, 1, 6, 21, 45)) == (True, "2025-01-06")
    assert _session_flat_window(settings, datetime(2025, 1, 6, 21, 30)) == (False, None)
    # Summer: 16:45 EDT = 20:45 UTC.
    assert _session_flat_window(settings, datetime(2025, 7, 7, 20, 45)) == (True, "2025-07-07")


def test_missed_session_flat_window_is_detected_across_a_data_gap():
    settings = make_settings(
        execution={
            "eod_close_enabled": True,
            "broker_server_timezone": "America/New_York",
            "broker_server_close_time": "17:00",
            "eod_close_buffer_minutes": 15,
            "eod_close_days": (0, 1, 2, 3, 4),
            "cancel_pending_at_eod": True,
        },
        backtest={"overnight_rule": "enforced"},
    )
    # Friday 16:30 EST bar closes at 16:45; next available bar is Sunday 18:00.
    missed = _missed_session_flat_date(
        settings,
        datetime(2025, 1, 10, 21, 45),
        datetime(2025, 1, 12, 23, 0),
        set(),
    )
    assert missed is not None
    assert missed[0] == "2025-01-10"
    assert missed[1].isoformat() == "2025-01-10T21:45:00+00:00"


def test_missed_session_flat_window_ignores_already_flattened_date():
    settings = make_settings(
        execution={
            "eod_close_enabled": True,
            "broker_server_timezone": "America/New_York",
            "broker_server_close_time": "17:00",
            "eod_close_buffer_minutes": 15,
            "eod_close_days": (0, 1, 2, 3, 4),
            "cancel_pending_at_eod": True,
        },
        backtest={"overnight_rule": "enforced"},
    )
    missed = _missed_session_flat_date(
        settings,
        datetime(2025, 1, 10, 21, 45),
        datetime(2025, 1, 12, 23, 0),
        {"2025-01-10"},
    )
    assert missed is None


def _buy_order() -> PendingOrder:
    return PendingOrder(
        order_id="swap-buy",
        cycle_id="cycle-1",
        candidate_key="STANDALONE_MONTHLY|line|BUY",
        kind="STANDALONE_MONTHLY",
        side="BUY",
        entry_price=100.5,
        stop_loss=94.5,
        take_profit=106.5,
        lot_size=0.01,
        reference_price=100.0,
    )


def test_swap_accrues_at_rollover_and_does_not_skip_when_prior_bar_is_before_rollover():
    settings = make_settings(
        costs={
            "swap_long_per_lot_per_night": 5.0,
            "swap_short_per_lot_per_night": 7.0,
        },
        execution={
            "rollover_time": "17:00",
            "rollover_timezone": "America/New_York",
            "rollover_days": (0, 1, 2, 3, 4),
            "triple_swap_weekday": 2,
            "triple_swap_multiplier": 3.0,
        },
    )
    broker = PaperBroker(settings)
    broker.place_limit_order(_buy_order())
    # Monday 15:30 EST (20:30 UTC): fill; brackets not touched.
    fill_bar = Candle(datetime(2025, 1, 6, 20, 30), 101.0, 102.0, 100.0, 101.0)
    events = broker.process_bar(fill_bar)
    assert len(events.fills) == 1

    # Monday 16:45 EST is before rollover: must not mark Monday processed.
    assert broker.accrue_swap(datetime(2025, 1, 6, 21, 45)) == pytest.approx(0.0)
    # At Monday 17:00 EST the rollover is crossed and the long charge accrues.
    assert broker.accrue_swap(datetime(2025, 1, 6, 22, 0)) == pytest.approx(0.05)
    # Repeated bars after the same rollover must not double charge.
    assert broker.accrue_swap(datetime(2025, 1, 6, 22, 15)) == pytest.approx(0.0)
    # Tuesday pre-rollover must not skip Tuesday's later charge.
    assert broker.accrue_swap(datetime(2025, 1, 7, 21, 45)) == pytest.approx(0.0)
    assert broker.accrue_swap(datetime(2025, 1, 7, 22, 0)) == pytest.approx(0.05)
    # Wednesday triple rollover.
    assert broker.accrue_swap(datetime(2025, 1, 8, 22, 0)) == pytest.approx(0.15)

    ticket = broker.open_positions()[0].ticket
    trade = broker.close_position(ticket, 101.0, datetime(2025, 1, 8, 22, 15), "TEST_CLOSE")
    assert trade is not None
    assert trade.swap_cost == pytest.approx(0.25)


def test_swap_rollover_days_are_profile_configurable(tmp_path: Path):
    profile = json.loads(json.dumps(DEFAULT_BROKER_PROFILE))
    profile["costs"]["rollover_days"] = [0, 2]
    saved = validate_broker_profile(profile)
    settings = apply_broker_profile(make_settings(), saved)
    assert settings.execution.rollover_days == (0, 2)

    broken = json.loads(json.dumps(saved))
    broken["costs"]["rollover_days"] = [0, 0]
    with pytest.raises(ValueError, match="unique weekday"):
        validate_broker_profile(broken)


def test_oos_exposure_log_is_append_only_and_hashes_settings_and_data(tmp_path: Path):
    log = tmp_path / "state" / "oos_exposure.jsonl"
    dataset = tmp_path / "sample.csv"
    dataset.write_text("timestamp,value\n2025-01-01,1\n", encoding="utf-8")
    first = append_oos_exposure(
        log,
        source="test",
        run_id="run-1",
        period="out_of_sample",
        start="2020-01-01",
        end="2026-01-30",
        dataset_path=dataset,
        effective_settings={"tolerance": 25},
    )
    second = append_oos_exposure(
        log,
        source="test",
        run_id="run-2",
        period="out_of_sample",
        start="2020-01-01",
        end="2026-01-30",
        dataset_path=dataset,
        effective_settings={"tolerance": 30},
    )
    records = read_oos_exposures(log)
    assert len(records) == 2
    assert first["prior_exposure_count"] == 0
    assert second["prior_exposure_count"] == 1
    assert first["dataset_sha256"]
    assert first["effective_settings_sha256"] != second["effective_settings_sha256"]


def test_broker_profile_cannot_be_applied_to_live_execution():
    base = make_settings()
    live = replace(
        base,
        execution=replace(base.execution, mode="live", live_trading_enabled=True),
    )
    with pytest.raises(ValueError, match="non-live simulation runs"):
        apply_broker_profile(live, validate_broker_profile(DEFAULT_BROKER_PROFILE))


def test_backtest_cost_metadata_exposes_broker_simulation_assumptions():
    settings = make_settings(
        account={"currency": "USD", "contract_size": 100.0, "leverage": 100.0},
        execution={
            "rollover_time": "17:00",
            "rollover_timezone": "America/New_York",
            "rollover_days": (0, 1, 2, 3, 4),
            "triple_swap_weekday": 2,
            "triple_swap_multiplier": 3.0,
        },
    )
    result = run_simulation(backtest_candles(), settings, label="broker-cost-metadata")
    costs = result.metrics["cost_model"]
    assert costs["account_assumptions"] == {
        "currency": "USD",
        "initial_balance": 10000.0,
        "contract_size_oz_per_lot": 100.0,
        "leverage_informational_only": 100.0,
        "margin_simulation": "not_implemented",
    }
    assert costs["rollover"]["days"] == [0, 1, 2, 3, 4]
    assert costs["rollover"]["triple_swap_weekday"] == 2
    assert costs["spread_application"] == "single_price_reconstruction_using_fallback"
    assert costs["session_close"]["flat_events"] == 0


def test_run_provenance_fingerprints_dataset_source_and_effective_settings(tmp_path: Path):
    dataset = tmp_path / "XAUUSD_15m.csv"
    dataset.write_text("timestamp,bid\n2025-01-01T00:00:00+00:00,100\n", encoding="utf-8")
    source = tmp_path / "src"
    source.mkdir()
    module = source / "engine.py"
    module.write_text("VALUE = 1\n", encoding="utf-8")

    first = build_run_provenance(
        dataset_path=dataset, source_root=source, effective_settings={"tolerance": 25}
    )
    assert first["dataset_sha256"]
    assert first["source_sha256"]
    assert first["effective_settings_sha256"]
    assert first["engine_mode"] == "streaming_csv_replay"
    assert first["entry_candle_policy"] == "conservative_no_entry_candle_tp"

    module.write_text("VALUE = 2\n", encoding="utf-8")
    second = build_run_provenance(
        dataset_path=dataset, source_root=source, effective_settings={"tolerance": 25}
    )
    assert second["source_sha256"] != first["source_sha256"]
    assert second["dataset_sha256"] == first["dataset_sha256"]

    dataset.write_text(dataset.read_text(encoding="utf-8") + "2025-01-01T00:15:00+00:00,101\n", encoding="utf-8")
    third = build_run_provenance(
        dataset_path=dataset, source_root=source, effective_settings={"tolerance": 25}
    )
    assert third["dataset_sha256"] != second["dataset_sha256"]
