"""Runner tests: validation, settings isolation, lifecycle and failure handling.

The engine is injected (see ``webui_fakes``) so these tests are fast and never
touch the real dataset, reports or configuration.
"""

from __future__ import annotations

import hashlib
import json
import threading
from dataclasses import dataclass
from pathlib import Path

import pytest

from xauusd_bot.backtest import BacktestResult, RefreshCancelFailed
from xauusd_bot.systems.advanced_analysis import ANALYSIS_SCHEMA_VERSION
from xauusd_bot.webui.runner import (
    BacktestRunner,
    RunnerBusyError,
    RunnerConfigError,
    RunnerValidationError,
    count_trades_by_side,
)
from xauusd_bot.webui.store import RunStore

from webui_fakes import (
    DATASET_NAME,
    SINGLE_PRICE_NAME,
    FakeProject,
    FakeResult,
    FakeTrade,
    make_engine,
    make_project,
    write_single_price_csv,
)


@pytest.fixture()
def project(tmp_path: Path) -> FakeProject:
    return make_project(tmp_path)


@dataclass
class Harness:
    project: FakeProject
    runner: BacktestRunner
    engine: object


def build(project: FakeProject, **engine_kwargs) -> Harness:
    engine = make_engine(**engine_kwargs)
    runner = BacktestRunner(
        RunStore(project.runs_root),
        project.root,
        config_path=project.config_path,
        engine=engine.adapter,
    )
    return Harness(project=project, runner=runner, engine=engine)


def payload(**overrides) -> dict[str, object]:
    body: dict[str, object] = {
        "dataset": DATASET_NAME,
        "start": "2024-01-01",
        "end": "2024-03-31",
        "stop_loss": 6.0,
        "take_profit": 6.0,
        "confluence_tolerance_pips": 25.0,
        "confluence_entry_reference": "monthly",
        "line_credit_ownership": "monthly",
        "label": "unit test",
    }
    body.update(overrides)
    return body


def file_hash(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


# -- 0. session calendar preview and CSV --------------------------------------


def test_calendar_preview_lists_dst_aware_deadlines(project: FakeProject):
    harness = build(project)
    data = harness.runner.calendar_preview("2024-01-01", "2024-01-10")

    assert data["deadline_count"] == 8  # weekdays only
    assert data["regular_count"] == 8
    assert data["early_close_count"] == 0
    assert data["closed_date_count"] == 2  # 6 and 7 January
    assert data["calendar"]["label"] == "SIMULATED / NOT VERIFIED AGAINST A REAL BROKER"
    first = data["deadlines"][0]
    assert first["session_date"] == "2024-01-01"
    assert first["deadline_local"].endswith("-05:00")  # EST
    assert first["deadline_utc"].endswith("21:45:00+00:00")
    summer = harness.runner.calendar_preview("2024-07-01", "2024-07-01")
    assert summer["deadlines"][0]["deadline_utc"].endswith("20:45:00+00:00")  # EDT
    assert data["warnings"][0].startswith("Session calendar is SIMULATED")


def test_calendar_preview_rejects_an_inverted_range(project: FakeProject):
    harness = build(project)
    with pytest.raises(RunnerValidationError):
        harness.runner.calendar_preview("2024-02-01", "2024-01-01")


def test_calendar_csv_export_round_trips(project: FakeProject):
    harness = build(project)
    exported = harness.runner.calendar_csv_export()
    assert exported.splitlines()[0] == (
        "date,status,close_time,buffer_minutes,description,source,confirmed"
    )
    parsed = harness.runner.calendar_csv_import(
        "2024-07-04,CLOSED,,,Independence Day,broker,false\n"
        "2024-11-29,EARLY_CLOSE,13:30,15,Day after Thanksgiving,broker,false\n"
    )
    assert parsed["errors"] == []
    assert parsed["count"] == 2
    assert parsed["holidays"][0]["date"] == "2024-07-04"
    assert parsed["early_closes"][0]["close_time"] == "13:30"
    assert parsed["early_closes"][0]["buffer_minutes"] == 15


def test_calendar_csv_import_reports_unknown_status(project: FakeProject):
    harness = build(project)
    parsed = harness.runner.calendar_csv_import("2024-07-04,PARTY,,,")
    assert parsed["count"] == 0
    assert parsed["errors"]


def test_calendar_preview_reflects_saved_overrides(project: FakeProject):
    harness = build(project)
    profile = harness.runner.get_broker_profile()
    profile["session"]["calendar"]["holidays"] = [
        {"date": "2024-01-02", "description": "test closure"}
    ]
    harness.runner.save_broker_profile(profile)
    data = harness.runner.calendar_preview("2024-01-01", "2024-01-05")
    assert data["deadline_count"] == 4
    assert any(
        item["date"] == "2024-01-02" for item in data["closed_dates"]
    )


# -- 1. dataset catalog -------------------------------------------------------


def test_only_bidask_feeds_are_offered(project: FakeProject):
    write_single_price_csv(project.root / SINGLE_PRICE_NAME)
    harness = build(project)

    names = [info.name for info in harness.runner.datasets()]

    assert names == [DATASET_NAME]
    assert SINGLE_PRICE_NAME not in names
    info = harness.runner.datasets()[0]
    assert info.bars == 366
    assert info.first_timestamp == "2024-01-01 00:00:00"
    assert info.last_timestamp == "2024-12-31 00:00:00"


def test_bootstrap_exposes_unresolved_confluence_and_baseline(project: FakeProject):
    harness = build(project)
    bootstrap = harness.runner.bootstrap()

    assert bootstrap["pip_value"] == pytest.approx(0.10)
    assert bootstrap["stop_loss"] == {"pips": 60.0, "dollars": 6.0}
    assert bootstrap["take_profit"] == {"pips": 60.0, "dollars": 6.0}
    assert bootstrap["confluence"] == {
        "confluence_tolerance_pips": None,
        "confluence_entry_reference": None,
        "line_credit_ownership": None,
    }
    assert bootstrap["primary_dataset"] == DATASET_NAME
    assert bootstrap["broker_profile"]["profile_status"] == "HYPOTHETICAL_NOT_BROKER_VERIFIED"
    assert bootstrap["broker_profile"]["simulation_only"] is True
    assert bootstrap["busy"] is None


def test_review_exposes_the_effective_hypothetical_broker_assumptions(project: FakeProject):
    harness = build(project)
    prepared = harness.runner.validate(payload())
    review = prepared.review()
    assert review["contract_size_oz_per_lot"] == pytest.approx(100.0)
    assert review["leverage"] == pytest.approx(100.0)
    assert review["margin_simulation"] == "NOT_MODELLED"
    assert review["broker_profile_status"] == "HYPOTHETICAL_NOT_BROKER_VERIFIED"
    assert review["session_close"]["enabled"] is True


# -- 2. validation ------------------------------------------------------------


@pytest.mark.parametrize(
    "field",
    [
        "confluence_tolerance_pips",
    ],
)
def test_every_confluence_value_is_required(project: FakeProject, field: str):
    harness = build(project)
    body = payload()
    body[field] = None

    with pytest.raises(RunnerValidationError) as caught:
        harness.runner.validate(body)

    assert field in caught.value.errors
    assert "unresolved" in caught.value.errors[field]


def test_no_default_confluence_value_is_ever_invented(project: FakeProject):
    harness = build(project)
    body = payload()
    for field in (
        "confluence_tolerance_pips",
    ):
        body.pop(field)

    with pytest.raises(RunnerValidationError) as caught:
        harness.runner.validate(body)

    assert set(caught.value.errors) == {
        "confluence_tolerance_pips",
    }
    # Nothing was created by a rejected request.
    assert harness.runner.store.list_runs() == []


@pytest.mark.parametrize(
    "overrides",
    [
        {"start": "2024-04-01", "end": "2024-03-01"},
        {"start": "", "end": "2024-03-01"},
        {"start": "not-a-date"},
        {"start": "2023-01-01", "end": "2023-02-01"},
        {"start": "2030-01-01", "end": "2030-12-31"},
    ],
)
def test_invalid_date_ranges_are_rejected(project: FakeProject, overrides: dict[str, object]):
    harness = build(project)
    with pytest.raises(RunnerValidationError) as caught:
        harness.runner.validate(payload(**overrides))
    assert set(caught.value.errors) & {"start", "end"}


@pytest.mark.parametrize(
    "overrides",
    [
        {"stop_loss": 0},
        {"stop_loss": -6},
        {"take_profit": 0},
        {"stop_loss": "6.0"},
        {"take_profit": None},
        {"stop_loss": 100000},
        {"confluence_tolerance_pips": 0},
        {"confluence_tolerance_pips": -1},
        {"confluence_entry_reference": "daily"},
        {"line_credit_ownership": "weekly-only"},
    ],
)
def test_invalid_numbers_and_choices_are_rejected(project: FakeProject, overrides: dict[str, object]):
    harness = build(project)
    with pytest.raises(RunnerValidationError) as caught:
        harness.runner.validate(payload(**overrides))
    assert caught.value.errors


def test_unknown_dataset_and_unknown_fields_are_rejected(project: FakeProject):
    harness = build(project)

    with pytest.raises(RunnerValidationError) as caught:
        harness.runner.validate(payload(dataset="data/xauusd_m5.csv"))
    assert "dataset" in caught.value.errors

    with pytest.raises(RunnerValidationError) as caught:
        harness.runner.validate(payload(optimize=True))
    assert "payload" in caught.value.errors


# -- 3. settings isolation ----------------------------------------------------


def test_sl_and_tp_overrides_are_per_run_and_never_global(project: FakeProject):
    harness = build(project)
    config_before = file_hash(project.config_path)

    harness.runner.submit(payload(stop_loss=6.0, take_profit=6.0))
    assert harness.runner.wait_for_idle(30)
    first = harness.runner.store.list_runs()[0]

    harness.runner.submit(payload(stop_loss=3.0, take_profit=9.0))
    assert harness.runner.wait_for_idle(30)
    second = next(
        run for run in harness.runner.store.list_runs() if run.run_id != first.run_id
    )

    first_orders = first.meta["effective_settings"]["orders"]
    second_orders = second.meta["effective_settings"]["orders"]
    assert first_orders["stop_loss_pips"] == pytest.approx(60.0)
    assert second_orders["stop_loss_pips"] == pytest.approx(30.0)
    assert second_orders["take_profit_pips"] == pytest.approx(90.0)
    assert second.meta["request"]["stop_loss"] == 3.0

    # The loaded configuration object and the file on disk are untouched.
    assert harness.runner.base_settings().orders.stop_loss_pips == pytest.approx(60.0)
    assert harness.runner.base_settings().strategy.confluence_tolerance_pips is None
    assert file_hash(project.config_path) == config_before


def test_the_engine_receives_the_isolated_settings_and_window(project: FakeProject):
    harness = build(project)
    harness.runner.submit(payload(stop_loss=4.0, take_profit=8.0))
    assert harness.runner.wait_for_idle(30)

    settings = harness.engine.calls["settings"]
    assert settings.orders.stop_loss_pips == pytest.approx(40.0)
    assert settings.orders.take_profit_pips == pytest.approx(80.0)
    assert settings.strategy.confluence_tolerance_pips == pytest.approx(25.0)
    assert settings.strategy.confluence_entry_reference is None
    assert settings.strategy.line_credit_ownership is None
    # Tehran calendar dates are converted to UTC before entering the engine.
    assert harness.engine.calls["start"].strftime("%Y-%m-%d %H:%M:%S") == "2023-12-31 20:30:00"
    assert harness.engine.calls["end"].strftime("%Y-%m-%d %H:%M:%S") == "2024-03-31 20:29:59"
    stored = harness.runner.describe(harness.runner.active_run_id() or harness.runner.store.list_runs()[0].run_id)
    assert stored["date_range"]["start"].endswith("+0330")
    assert stored["date_range"]["end"].endswith("+0330")
    assert harness.engine.calls["dataset"] == project.dataset_path


# -- 4. lifecycle -------------------------------------------------------------


def test_successful_run_persists_report_summary_and_csv(project: FakeProject):
    harness = build(project, result=FakeResult(buy=2, sell=1))
    run = harness.runner.submit(payload())
    assert run["status"] == "QUEUED"
    assert harness.runner.wait_for_idle(30)

    detail = harness.runner.describe(run["run_id"])
    assert detail["status"] == "COMPLETED"
    assert detail["has_report"] is True
    summary = detail["summary"]
    assert summary["complete"] is True
    assert summary["trades"] == 3
    assert summary["buy_trades"] == 2
    assert summary["sell_trades"] == 1
    assert summary["net_profit"] == pytest.approx(3.75)
    assert summary["cycles"] == 3
    assert summary["evaluations"] == 5
    assert detail["artifacts"] == {
        "report": "report.json",
        "trades": "trades.csv",
        "equity": "equity.csv",
        "events": "events.jsonl",
        "trade_analysis": "trade_analysis.json",
    }

    directory = project.runs_root / run["run_id"]
    report = json.loads((directory / "report.json").read_text(encoding="utf-8"))
    assert report["metrics"]["net_profit"] == pytest.approx(3.75)
    assert len(report["trades"]) == 3
    trades_csv = (directory / "trades.csv").read_text(encoding="utf-8").strip().splitlines()
    assert trades_csv[0].startswith("trade_number")
    assert len(trades_csv) == 4
    equity_csv = (directory / "equity.csv").read_text(encoding="utf-8").strip().splitlines()
    assert equity_csv[0] == "time,balance,equity"
    assert len(equity_csv) == 3

    event_path = directory / "events.jsonl"
    event_lines = [json.loads(line) for line in event_path.read_text(encoding="utf-8").splitlines()]
    assert [item["sequence"] for item in event_lines] == list(range(1, len(event_lines) + 1))
    assert [item["event_type"] for item in event_lines] == [
        "RUN_QUEUED", "RUN_STARTED", "FAKE_ENGINE_REPLAY", "RUN_COMPLETED"
    ]
    assert all(item["run_id"] == run["run_id"] for item in event_lines)
    assert harness.runner.store.read_run_artifact(run["run_id"], "events.jsonl") == event_path.read_bytes()
    report_ledger = report["event_ledger"]
    assert report_ledger["event_count"] == len(event_lines)
    assert report_ledger["sha256"] == file_hash(event_path)
    advanced = json.loads((directory / "trade_analysis.json").read_text(encoding="utf-8"))
    assert advanced["strategy_feedback_enabled"] is False
    assert advanced["trade_summary"]["trades"] == 3
    # Every freshly written artifact states its document schema version. Phase 2.2
    # raised it to 2 (additive spacing/coverage fields, narrowed VERIFIED).
    assert advanced["schema_version"] == ANALYSIS_SCHEMA_VERSION == 2
    # This fake engine records no execution SHA-256, so MAE/MFE are NOT_REQUESTED
    # and the analysis is degraded; the trading run itself stays COMPLETED.
    assert report["advanced_trade_analysis"]["status"] == "DEGRADED"
    assert report["advanced_trade_analysis"]["ledger_valid"] is True


def test_buy_and_sell_counts_come_from_closed_trades_only():
    trades = [FakeTrade("BUY"), FakeTrade("BUY"), FakeTrade("SELL")]
    assert count_trades_by_side(trades) == (2, 1)
    assert count_trades_by_side([]) == (0, 0)
    # A trade with no usable side is never guessed into BUY or SELL.
    assert count_trades_by_side([FakeTrade(""), FakeTrade("UNKNOWN")]) == (0, 0)


def test_buy_and_sell_counts_ignore_order_events_and_evaluations(project: FakeProject):
    result = FakeResult(buy=1, sell=4)
    result.order_events = [{"action": "PLACED"}] * 50
    result.evaluations = [{"eligible": True}] * 50
    harness = build(project, result=result)

    run = harness.runner.submit(payload())
    assert harness.runner.wait_for_idle(30)

    summary = harness.runner.describe(run["run_id"])["summary"]
    assert summary["buy_trades"] == 1
    assert summary["sell_trades"] == 4
    assert summary["trades"] == 5


def test_failed_run_records_the_error_and_stores_no_report(project: FakeProject):
    harness = build(project, error=RuntimeError("synthetic engine explosion"))

    run = harness.runner.submit(payload())
    assert harness.runner.wait_for_idle(30)

    detail = harness.runner.describe(run["run_id"])
    assert detail["status"] == "FAILED"
    assert "synthetic engine explosion" in detail["error"]
    assert detail["has_report"] is False
    assert detail["summary"]["complete"] is False
    assert detail["summary"]["status"] == "FAILED"
    event_path = project.runs_root / run["run_id"] / "events.jsonl"
    events = [json.loads(line) for line in event_path.read_text(encoding="utf-8").splitlines()]
    assert events[-1]["event_type"] == "RUN_FAILED"


def test_market_data_failure_is_a_failed_run(project: FakeProject):
    harness = build(project, load_error=ValueError("CSV file not found"))

    run = harness.runner.submit(payload())
    assert harness.runner.wait_for_idle(30)

    detail = harness.runner.describe(run["run_id"])
    assert detail["status"] == "FAILED"
    assert "CSV file not found" in detail["error"]


# -- 5. RefreshCancelFailed ---------------------------------------------------


def aborted_failure() -> RefreshCancelFailed:
    partial = BacktestResult(
        instrument="XAUUSD",
        settings={},
        start="2024-01-01 00:00:00",
        end="2024-01-10 00:00:00",
        bars=10,
        cycles=[{"cycle_id": "2024-01/2024-W01"}],
        order_events=[
            {"action": "CANCELLED", "order_id": "o0", "reason": "CYCLE_REFRESH"},
            {"action": "CANCEL_FAILED", "order_id": "o1", "outcome": "STILL_PENDING", "is_pending": True},
        ],
        trades=[FakeTrade("BUY"), FakeTrade("SELL")],
        equity_curve=[{"time": "2024-01-01 00:00:00", "balance": 10000.0, "equity": 10000.0}],
        warnings=("A level refresh was blocked.",),
        performance_valid=False,
    )
    details = {
        "reason": "REFRESH_CANCEL_FAILED",
        "time": "2024-01-05 00:00:00",
        "cycle_id": "2024-02/2024-W05",
        "previous_cycle_id": "2024-01/2024-W04",
        "order_ids": ["o1"],
        "orders": [{"order_id": "o1", "outcome": "STILL_PENDING", "is_pending": True}],
        "state": {"cycle_id": "2024-01/2024-W04", "pending_order_ids": ["o1"]},
        "bars_processed": 4,
        "requested_bars": 10,
        "last_processed_bar": "2024-01-04 00:00:00",
    }
    return RefreshCancelFailed(details, partial)


def test_refresh_cancelled_run_is_aborted_with_partial_result(project: FakeProject):
    harness = build(project, error=aborted_failure())

    run = harness.runner.submit(payload())
    assert harness.runner.wait_for_idle(30)

    detail = harness.runner.describe(run["run_id"])
    assert detail["status"] == "ABORTED"
    assert "REFRESH_CANCEL_FAILED" in detail["error"]
    summary = detail["summary"]
    assert summary["complete"] is False
    assert summary["trades_complete"] is False
    assert summary["buy_trades"] == 1
    assert summary["sell_trades"] == 1
    assert summary["net_profit"] is None
    assert summary["bars"] == 4
    assert summary["bars_requested"] == 10
    assert summary["last_processed_bar"] == "2024-01-04 00:00:00"
    assert any("aborted" in warning.lower() for warning in summary["warnings"])

    directory = project.runs_root / run["run_id"]
    document = json.loads((directory / "report.json").read_text(encoding="utf-8"))
    assert document["status"] == "ABORTED"
    assert document["partial"] is True
    assert document["partial_result"]["metrics"] is None
    assert len(document["partial_result"]["trades"]) == 2
    assert document["refresh_failure"]["reason"] == "REFRESH_CANCEL_FAILED"
    assert document["refresh_failure"]["order_ids"] == ["o1"]
    assert document["advanced_trade_analysis"]["strategy_feedback_enabled"] is False
    # The analysis of an aborted run is a partial (degraded) analysis, while the
    # trading run keeps its own ABORTED outcome.
    assert document["advanced_trade_analysis"]["status"] == "DEGRADED"
    assert document["advanced_trade_analysis"]["partial_run"] is True
    assert document["advanced_trade_analysis"]["ledger_valid"] is True
    assert detail["status"] == "ABORTED"
    advanced = json.loads((directory / "trade_analysis.json").read_text(encoding="utf-8"))
    assert advanced["run_status"] == "ABORTED"
    assert advanced["event_ledger_integrity"]["integrity_status"] == "VALID_ABORTED"
    assert advanced["trade_summary"]["trades"] == 2
    assert len(document["audit_events"]["all"]) == 2
    assert len(document["audit_events"]["cancel_failed"]) == 1
    event_path = directory / "events.jsonl"
    event_records = [json.loads(line) for line in event_path.read_text(encoding="utf-8").splitlines()]
    assert event_records[-1]["event_type"] == "RUN_ABORTED"

    trades_csv = (directory / "trades.csv").read_text(encoding="utf-8").strip().splitlines()
    assert len(trades_csv) == 3  # header + two closed trades
    assert (directory / "equity.csv").exists()


# -- 6. single active run and duplicate submissions ---------------------------


def test_only_one_run_may_be_active(project: FakeProject):
    gate = threading.Event()
    harness = build(project, gate=gate)

    first = harness.runner.submit(payload())
    assert harness.engine.wait_for_run_start(10)
    with pytest.raises(RunnerBusyError) as caught:
        harness.runner.submit(payload(label="second"))
    assert caught.value.active_run_id == first["run_id"]

    gate.set()
    assert harness.runner.wait_for_idle(30)
    assert len(harness.runner.store.list_runs()) == 1


def test_duplicate_client_token_returns_the_same_run(project: FakeProject):
    gate = threading.Event()
    harness = build(project, gate=gate)

    first = harness.runner.submit(payload(client_token="token-1"))
    assert harness.engine.wait_for_run_start(10)
    again = harness.runner.submit(payload(client_token="token-1"))
    assert again["run_id"] == first["run_id"]

    gate.set()
    assert harness.runner.wait_for_idle(30)
    later = harness.runner.submit(payload(client_token="token-1"))
    assert later["run_id"] == first["run_id"]
    assert len(harness.runner.store.list_runs()) == 1


def test_a_second_run_is_allowed_after_the_first_finishes(project: FakeProject):
    harness = build(project)
    harness.runner.submit(payload())
    assert harness.runner.wait_for_idle(30)
    harness.runner.submit(payload(label="second"))
    assert harness.runner.wait_for_idle(30)
    assert len(harness.runner.store.list_runs()) == 2


# -- 7. restart recovery ------------------------------------------------------


def test_restart_marks_an_interrupted_run_abandoned(project: FakeProject):
    gate = threading.Event()
    harness = build(project, gate=gate)
    run = harness.runner.submit(payload())
    assert harness.engine.wait_for_run_start(10)

    # A new process would see RUNNING in meta.json and no worker behind it.
    fresh = BacktestRunner(
        RunStore(project.runs_root),
        project.root,
        config_path=project.config_path,
        engine=make_engine().adapter,
    )
    # A real process restart closes the old file descriptor before recovery.
    # Simulate that boundary so the old in-process test worker cannot append
    # a second terminal record after the replacement runner marks ABANDONED.
    active_job = harness.runner._active
    assert active_job is not None and active_job.event_ledger is not None
    active_job.event_ledger.close()
    active_job.event_ledger = None

    recovered = fresh.recover_interrupted()

    assert recovered == [run["run_id"]]
    detail = fresh.describe(run["run_id"])
    assert detail["status"] == "ABANDONED"
    assert "restarted" in (detail["error"] or "")
    assert detail["summary"]["complete"] is False
    event_path = project.runs_root / run["run_id"] / "events.jsonl"
    event_records = [json.loads(line) for line in event_path.read_text(encoding="utf-8").splitlines()]
    assert event_records[-1]["event_type"] == "RUN_ABANDONED"
    assert [record["sequence"] for record in event_records] == list(range(1, len(event_records) + 1))

    # Releasing the still-alive worker lets it finish and report the real result.
    gate.set()
    assert harness.runner.wait_for_idle(30)


def test_recovery_leaves_finished_runs_alone(project: FakeProject):
    harness = build(project)
    harness.runner.submit(payload())
    assert harness.runner.wait_for_idle(30)
    fresh = BacktestRunner(
        RunStore(project.runs_root),
        project.root,
        config_path=project.config_path,
        engine=make_engine().adapter,
    )
    assert fresh.recover_interrupted() == []
    assert harness.runner.store.list_runs()[0].status == "COMPLETED"


# -- 8. configuration failure -------------------------------------------------


def test_missing_configuration_is_a_config_error(tmp_path: Path):
    root = tmp_path / "empty"
    root.mkdir()
    runner = BacktestRunner(RunStore(tmp_path / "runs"), root, config_path=root / "missing.yaml")
    with pytest.raises(RunnerConfigError):
        runner.bootstrap()


# -- 9. analysis status (D6) --------------------------------------------------


def test_completed_run_without_recorded_source_provenance_is_degraded(
    project: FakeProject,
):
    """The run stays COMPLETED; its analysis is honestly degraded.

    The fake engine records no execution-dataset SHA-256, so MAE/MFE cannot be
    verified. That is ``NOT_REQUESTED`` and must degrade the analysis (Phase 2.1)
    without touching the trading run's own outcome.
    """
    harness = build(project, result=FakeResult(buy=2, sell=1))
    run = harness.runner.submit(payload())
    assert harness.runner.wait_for_idle(30)

    detail = harness.runner.describe(run["run_id"])
    assert detail["status"] == "COMPLETED"
    assert detail["summary"]["advanced_trade_analysis_status"] == "DEGRADED"
    assert any(
        "NOT_REQUESTED" in warning
        for warning in detail["summary"]["advanced_trade_analysis_warnings"]
    )
    directory = project.runs_root / run["run_id"]
    block = json.loads((directory / "report.json").read_text(encoding="utf-8"))[
        "advanced_trade_analysis"
    ]
    assert block["status"] == "DEGRADED"
    assert block["ledger_valid"] is True
    assert block["ledger_integrity_status"] == "VALID_COMPLETED"
    assert block["partial_run"] is False
    assert block["warnings"]
    advanced = json.loads((directory / "trade_analysis.json").read_text(encoding="utf-8"))
    assert advanced["event_ledger_integrity"]["integrity_status"] == "VALID_COMPLETED"


def test_incomplete_ledger_marks_the_analysis_invalid_and_keeps_the_run_outcome(
    project: FakeProject, monkeypatch: pytest.MonkeyPatch
):
    import xauusd_bot.webui.runner as runner_module

    real_reader = runner_module.read_event_ledger

    def incomplete_reader(path, **kwargs):
        # Read the real ledger first, so nothing about the run changes; only the
        # integrity verdict is the one an unterminated ledger would produce.
        real_reader(path, **kwargs)
        return [], {
            "available": True,
            "valid": False,
            "integrity_status": "INCOMPLETE",
            "lifecycle_complete": False,
            "event_count": 4,
            "terminal_event": None,
            "terminal_event_present": False,
            "errors": ["Event Ledger has no terminal lifecycle event"],
        }

    monkeypatch.setattr(runner_module, "read_event_ledger", incomplete_reader)
    harness = build(project, result=FakeResult(buy=1, sell=1))
    run = harness.runner.submit(payload())
    assert harness.runner.wait_for_idle(30)

    detail = harness.runner.describe(run["run_id"])
    # The trading run keeps its own outcome; only the analysis is invalid.
    assert detail["status"] == "COMPLETED"
    assert detail["summary"]["advanced_trade_analysis_status"] == "INVALID"
    assert detail["summary"]["advanced_trade_analysis_warnings"]
    directory = project.runs_root / run["run_id"]
    block = json.loads((directory / "report.json").read_text(encoding="utf-8"))[
        "advanced_trade_analysis"
    ]
    assert block["status"] == "INVALID"
    assert block["ledger_valid"] is False
    assert block["ledger_integrity_status"] == "INCOMPLETE"
    assert any("INCOMPLETE" in warning for warning in block["warnings"])
    # Retained for diagnostics, and still registered so the UI can name it.
    assert (directory / "trade_analysis.json").is_file()
    assert detail["artifacts"]["trade_analysis"] == "trade_analysis.json"


def test_analysis_generation_failure_is_isolated_from_the_run(
    project: FakeProject, monkeypatch: pytest.MonkeyPatch
):
    import xauusd_bot.webui.runner as runner_module

    def explode(self, *args, **kwargs):
        raise RuntimeError("synthetic analyser failure")

    monkeypatch.setattr(runner_module.AdvancedTradeAnalysisSystem, "analyze", explode)
    harness = build(project, result=FakeResult(buy=1, sell=0))
    run = harness.runner.submit(payload())
    assert harness.runner.wait_for_idle(30)

    detail = harness.runner.describe(run["run_id"])
    assert detail["status"] == "COMPLETED"
    assert detail["summary"]["advanced_trade_analysis_status"] == "FAILED"
    assert "trade_analysis" not in detail["artifacts"]
    block = json.loads(
        (project.runs_root / run["run_id"] / "report.json").read_text(encoding="utf-8")
    )["advanced_trade_analysis"]
    assert block["status"] == "FAILED"
    assert "synthetic analyser failure" in block["error"]
    assert block["filename"] is None


def test_analysis_artifact_write_failure_is_failed_not_completed(
    project: FakeProject, monkeypatch: pytest.MonkeyPatch
):
    harness = build(project, result=FakeResult(buy=1, sell=1))
    store = harness.runner.store
    real_writer = store.write_run_json

    def failing_writer(run_id, filename, data):
        if filename == "trade_analysis.json":
            raise OSError("synthetic write failure")
        return real_writer(run_id, filename, data)

    monkeypatch.setattr(store, "write_run_json", failing_writer)
    run = harness.runner.submit(payload())
    assert harness.runner.wait_for_idle(30)

    detail = harness.runner.describe(run["run_id"])
    assert detail["status"] == "COMPLETED"
    assert detail["summary"]["advanced_trade_analysis_status"] == "FAILED"
    assert "trade_analysis" not in detail["artifacts"]
    assert not (project.runs_root / run["run_id"] / "trade_analysis.json").exists()
