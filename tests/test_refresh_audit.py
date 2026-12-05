"""Permanent coverage for the persistent ABORTED audit of a failed refresh.

A ``RefreshCancelFailed`` stops the replay before the refresh bar, so the normal
report writer never runs. The audit module must therefore persist the whole
fragment - failure details, per-order outcomes, trades and equity - in a
standalone document that can never be mistaken for a completed backtest.

Every write goes to ``tmp_path``: no real report of the project is touched.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

import xauusd_bot.audit as audit_module
import xauusd_bot.backtest as backtest_module
import xauusd_bot.experiments as experiments_module
import xauusd_bot.main as main_module
from helpers import backtest_candles, daily, make_settings
from xauusd_bot.audit import (
    RefreshAuditError,
    build_refresh_failure_report,
    refresh_failure_path,
    write_refresh_failure_report,
)
from xauusd_bot.backtest import BacktestResult, RefreshCancelFailed, run_simulation
from xauusd_bot.broker import CancelOutcome, PaperBroker
from xauusd_bot.experiments import run_experiments


class FakeBroker(PaperBroker):
    """PaperBroker with a cancel contract that can lie, plus call accounting."""

    instances: list["FakeBroker"] = []
    behaviours: list[tuple[str, str]] = []

    def __init__(self, settings):
        super().__init__(settings)
        FakeBroker.instances.append(self)
        self.bars_processed: list[str] = []

    def _behaviour(self, ticket: str) -> str | None:
        for fragment, behaviour in FakeBroker.behaviours:
            if fragment in ticket:
                return behaviour
        return None

    def cancel_order(self, ticket: str) -> CancelOutcome:
        behaviour = self._behaviour(ticket)
        if behaviour is None:
            return super().cancel_order(ticket)
        if behaviour == "STILL_PENDING":
            return CancelOutcome.STILL_PENDING
        raise AssertionError(f"unknown behaviour: {behaviour}")

    def process_bar(self, candle):
        self.bars_processed.append(candle.open_time.date().isoformat())
        return super().process_bar(candle)


@pytest.fixture(autouse=True)
def _reset_fake_broker():
    FakeBroker.instances = []
    FakeBroker.behaviours = []
    yield
    FakeBroker.instances = []
    FakeBroker.behaviours = []


def _pending_bars():
    """Two BUY limits stay pending; the June refresh cannot cancel one."""
    bars = backtest_candles("none")
    bars[-1] = daily(2025, 5, 1, 120, 125, 116, 118)
    bars.append(daily(2025, 5, 2, 118, 120, 115, 117))
    bars.append(daily(2025, 6, 2, 112, 114, 108, 111))
    return bars


def _pending_settings():
    return make_settings(
        orders={"max_pending_orders": 2},
        strategy={"confluence_tolerance_pips": 1.0, "order_sides": ("BUY", "SELL")},
    )


def _trade_then_pending_bars():
    """One position fills and closes before June, where a cancel fails."""
    bars = backtest_candles("none")
    bars[-1] = daily(2025, 5, 1, 112, 115, 109, 111)    # fills the 110.5 BUY
    bars.append(daily(2025, 5, 2, 112, 118, 109, 117))  # takes profit at 116.5
    bars.append(daily(2025, 6, 2, 113, 115, 110, 112))  # failed refresh
    return bars


def _trade_then_pending_settings():
    return make_settings(
        orders={"max_pending_orders": 3},
        strategy={"confluence_tolerance_pips": 1.0, "order_sides": ("BUY", "SELL")},
    )


def _abort(monkeypatch, *, bars=None, settings=None, behaviour=":L1|BUY"):
    monkeypatch.setattr(backtest_module, "PaperBroker", FakeBroker)
    FakeBroker.behaviours = [(behaviour, "STILL_PENDING")]
    with pytest.raises(RefreshCancelFailed) as caught:
        run_simulation(bars or _pending_bars(), settings or _pending_settings())
    return caught.value


def _written(failure, tmp_path: Path, name: str = "backtest.json"):
    path = write_refresh_failure_report(
        failure, refresh_failure_path(tmp_path / name), command="test"
    )
    return path, json.loads(path.read_text(encoding="utf-8"))


# -- 1 / 6. a successful write, labelled ABORTED ------------------------------


def test_aborted_audit_is_written_with_explicit_status(tmp_path, monkeypatch):
    failure = _abort(monkeypatch)
    path, document = _written(failure, tmp_path)

    assert path.exists()
    assert document["status"] == "ABORTED"
    assert document["partial"] is True
    assert document["error"]["type"] == "RefreshCancelFailed"
    assert document["error"]["reason"] == "REFRESH_CANCEL_FAILED"
    assert document["partial_result"]["status"] == "ABORTED"
    assert document["partial_result"]["partial"] is True
    # An incomplete replay never exposes metrics as a final result.
    assert document["partial_result"]["metrics"] is None
    assert document["partial_result"]["metrics_valid"] is False
    # The successful report path was never the write target.
    assert path != tmp_path / "backtest.json"
    assert not (tmp_path / "backtest.json").exists()


# -- 2. every order event survives --------------------------------------------


def test_all_order_events_are_persisted(tmp_path, monkeypatch):
    failure = _abort(monkeypatch)
    _path, document = _written(failure, tmp_path)

    events = document["audit_events"]["all"]
    assert events == failure.partial.order_events
    actions = {event["action"] for event in events}
    assert {"PLACED", "CANCELLED", "CANCEL_FAILED", "REFRESH_BLOCKED"} <= actions
    assert len(document["audit_events"]["refresh_blocked"]) == 1


# -- 3. cancelled and failed orders keep their real outcome -------------------


def test_cancelled_and_failed_order_details_are_preserved(tmp_path, monkeypatch):
    failure = _abort(monkeypatch)
    _path, document = _written(failure, tmp_path)

    cancelled = document["audit_events"]["cancelled"]
    failed = document["audit_events"]["cancel_failed"]
    assert len(cancelled) == 1
    assert len(failed) == 1
    assert cancelled[0]["reason"] == "CYCLE_REFRESH"

    problem = failed[0]
    assert problem["order_id"] in failure.details["order_ids"]
    assert problem["outcome"] == "STILL_PENDING"
    assert problem["is_pending"] is True
    assert "still lists the order as pending" in problem["detail"]

    refresh = document["refresh_failure"]
    assert refresh["order_ids"] == failure.details["order_ids"]
    assert refresh["orders"] == failure.details["orders"]
    assert refresh["orders"][0]["confirmed_gone"] is False


# -- 4. cycle ids and the state snapshot --------------------------------------


def test_cycle_ids_and_state_snapshot_are_preserved(tmp_path, monkeypatch):
    failure = _abort(monkeypatch)
    _path, document = _written(failure, tmp_path)

    refresh = document["refresh_failure"]
    assert refresh["cycle_id"] == "2025-05/2025-W18"
    assert refresh["previous_cycle_id"] == "2025-04/2025-W17"
    assert refresh["time"] == "2025-06-02 00:00:00"
    assert refresh["state"] == failure.details["state"]
    assert refresh["state"]["cycle_id"] == "2025-04/2025-W17"
    assert refresh["state"]["pending_order_ids"] == [
        refresh["orders"][0]["order_id"]
    ]
    assert document["partial_result"]["cycles"]


# -- 5. partial trades and equity ---------------------------------------------


def test_partial_trades_and_equity_are_persisted(tmp_path, monkeypatch):
    failure = _abort(
        monkeypatch,
        bars=_trade_then_pending_bars(),
        settings=_trade_then_pending_settings(),
        behaviour="|SELL",
    )
    _path, document = _written(failure, tmp_path)

    assert failure.partial.trades, "fixture must close one trade before the abort"
    assert document["partial_result"]["trades"] == [
        trade.to_dict() for trade in failure.partial.trades
    ]
    assert document["partial_result"]["trades_count"] == len(
        failure.partial.trades
    )
    assert document["partial_result"]["equity_curve"] == failure.partial.equity_curve
    assert len(document["partial_result"]["equity_curve"]) > 1


# -- 7. how much of the replay actually ran -----------------------------------


def test_processed_bar_count_and_last_processed_time_are_recorded(
    tmp_path, monkeypatch
):
    bars = _pending_bars()
    failure = _abort(monkeypatch, bars=bars)
    _path, document = _written(failure, tmp_path)

    metadata = document["run_metadata"]
    assert metadata["bars_processed"] == len(bars) - 1
    assert metadata["requested_bars"] == len(bars)
    assert metadata["last_processed_bar"] == "2025-05-02 00:00:00"
    assert metadata["aborted_at"] == "2025-06-02 00:00:00"
    assert metadata["performance_valid"] is False
    assert document["partial_result"]["bars_processed"] == len(bars) - 1


# -- 8. a previous successful report is never overwritten ---------------------


def test_previous_successful_report_is_never_overwritten(tmp_path, monkeypatch):
    successful = tmp_path / "backtest.json"
    successful.write_text('{"status": "COMPLETED"}', encoding="utf-8")
    failure = _abort(monkeypatch)

    path = write_refresh_failure_report(
        failure, refresh_failure_path(successful), command="test"
    )

    assert path == tmp_path / "backtest.refresh_failure.json"
    assert successful.read_text(encoding="utf-8") == '{"status": "COMPLETED"}'


# -- 9. repeated runs get unique names ----------------------------------------


def test_repeated_runs_use_unique_file_names(tmp_path, monkeypatch):
    failure = _abort(monkeypatch)
    target = tmp_path / "backtest.refresh_failure.json"

    first = write_refresh_failure_report(failure, target)
    second = write_refresh_failure_report(failure, target)
    third = write_refresh_failure_report(failure, target)

    assert len({first, second, third}) == 3
    assert [path.name for path in (first, second, third)] == [
        "backtest.refresh_failure.json",
        "backtest.refresh_failure-2.json",
        "backtest.refresh_failure-3.json",
    ]
    assert all(path.exists() for path in (first, second, third))


# -- 10. atomic replace -------------------------------------------------------


def test_audit_write_is_atomic(tmp_path, monkeypatch):
    failure = _abort(monkeypatch)
    target = tmp_path / "backtest.refresh_failure.json"

    def broken_replace(*_args, **_kwargs):
        raise OSError("simulated replace failure")

    monkeypatch.setattr(audit_module.os, "replace", broken_replace)
    with pytest.raises(RefreshAuditError):
        write_refresh_failure_report(failure, target)

    # Neither a partial document nor a temporary file is left behind.
    assert not target.exists()
    assert list(tmp_path.iterdir()) == []


# -- 11. serialisation failure ------------------------------------------------


def test_serialisation_failure_is_reported_and_leaves_no_file(
    tmp_path, monkeypatch
):
    failure = _abort(monkeypatch)
    target = tmp_path / "backtest.refresh_failure.json"

    def broken_dump(*_args, **_kwargs):
        raise TypeError("simulated serialisation failure")

    monkeypatch.setattr(audit_module.json, "dump", broken_dump)
    with pytest.raises(RefreshAuditError) as caught:
        write_refresh_failure_report(failure, target)

    assert caught.value.original is failure
    assert "simulated serialisation failure" in str(caught.value)
    assert not target.exists()
    assert list(tmp_path.iterdir()) == []


# -- 12. unusable report directory -------------------------------------------


def test_unusable_report_directory_is_reported(tmp_path, monkeypatch):
    failure = _abort(monkeypatch)
    blocker = tmp_path / "reports"
    blocker.write_text("this is a file, not a directory", encoding="utf-8")

    with pytest.raises(RefreshAuditError) as caught:
        write_refresh_failure_report(failure, blocker / "backtest.json")

    assert caught.value.original is failure
    assert "cannot create report directory" in str(caught.value)


# -- CLI helpers --------------------------------------------------------------


def _cli_settings():
    return _pending_settings()


def _cli_candles():
    return backtest_candles("none")


def _raise(exc):
    def failing(*_args, **_kwargs):
        raise exc

    return failing


# -- 13 / 14. CLI backtest: exit code 3 and a persisted audit -----------------


def test_cli_backtest_returns_exit_3_and_writes_the_audit(tmp_path, monkeypatch):
    failure = _abort(monkeypatch)
    successful = tmp_path / "backtest.json"
    successful.write_text('{"status": "COMPLETED"}', encoding="utf-8")

    monkeypatch.setattr(main_module, "_settings", lambda args: _cli_settings())
    monkeypatch.setattr(main_module, "_candles", lambda settings, override: _cli_candles())
    # CLI abort-path tests must not append synthetic test runs to the project's
    # operational append-only OOS exposure ledger.
    monkeypatch.setattr(main_module, "_record_oos_exposure", lambda *a, **k: None)
    monkeypatch.setattr(main_module, "run_simulation", _raise(failure))

    code = main_module.main(["backtest", "--report", str(successful)])

    assert code == 3
    audit_path = tmp_path / "backtest.refresh_failure.json"
    assert audit_path.exists()
    document = json.loads(audit_path.read_text(encoding="utf-8"))
    assert document["status"] == "ABORTED"
    assert document["run_metadata"]["command"] == "backtest"
    # The previous successful report is untouched.
    assert successful.read_text(encoding="utf-8") == '{"status": "COMPLETED"}'


# -- 15 / 16. CLI experiments: audit, kept rows, exit code 3 ------------------


def _fake_grid_run(failure):
    """One completed development run, then the aborting one."""

    calls = {"count": 0}

    def fake(candles, settings, *, start=None, end=None, prepared=None, label=""):
        calls["count"] += 1
        if calls["count"] == 1:
            return BacktestResult(
                instrument="XAUUSD",
                settings={},
                start="2025-04-01 00:00:00",
                end="2025-05-02 00:00:00",
                bars=18,
                metrics={"trades": 40, "net_profit": 12.5},
            )
        raise failure

    return fake


def _cli_experiments_argv(tmp_path):
    return [
        "experiments",
        "--report",
        str(tmp_path / "experiments.json"),
        "--tolerances",
        "20,25",
    ]


def test_cli_experiments_writes_audit_and_keeps_completed_rows(
    tmp_path, monkeypatch
):
    failure = _abort(monkeypatch)
    monkeypatch.setattr(main_module, "_settings", lambda args: _cli_settings())
    monkeypatch.setattr(
        main_module, "_candles", lambda settings, override: _cli_candles()
    )
    # This is an abort/report unit test, not a real OOS exposure event.
    monkeypatch.setattr(main_module, "_record_oos_exposure", lambda *a, **k: None)
    monkeypatch.setattr(
        experiments_module, "run_simulation", _fake_grid_run(failure)
    )

    code = main_module.main(_cli_experiments_argv(tmp_path))

    assert code == 3
    audit_path = tmp_path / "experiments.refresh_failure.json"
    assert audit_path.exists()
    audit = json.loads(audit_path.read_text(encoding="utf-8"))
    assert audit["status"] == "ABORTED"
    assert audit["run_metadata"]["command"] == "experiments"

    grid_path = tmp_path / "experiments.grid_aborted.json"
    assert grid_path.exists()
    grid = json.loads(grid_path.read_text(encoding="utf-8"))
    assert grid["status"] == "ABORTED"
    assert grid["partial"] is True
    assert grid["completed_count"] == 1
    assert grid["completed_rows"][0]["status"] == "COMPLETED"
    assert grid["completed_rows"][0]["partial"] is False
    assert grid["failed_run"]["status"] == "ABORTED"
    assert grid["failed_run"]["partial"] is True
    assert grid["audit_path"] == str(audit_path)
    # No further grid combination was run.
    assert not (tmp_path / "experiments.json").exists()


def test_run_experiments_keeps_completed_rows_and_stops(monkeypatch, tmp_path):
    failure = _abort(monkeypatch)
    monkeypatch.setattr(
        experiments_module, "run_simulation", _fake_grid_run(failure)
    )
    calls: list[str] = []

    with pytest.raises(experiments_module.ExperimentAborted) as caught:
        run_experiments(
            _cli_candles(),
            _cli_settings(),
            tolerances=(20.0, 25.0),
            progress=calls.append,
            abort_report=tmp_path / "experiments.json",
        )

    aborted = caught.value
    assert len(aborted.completed_rows) == 1
    assert aborted.completed_rows[0]["confluence_tolerance_pips"] == 20.0
    assert aborted.failed_run["confluence_tolerance_pips"] == 25.0
    assert aborted.failed_run["status"] == "ABORTED"
    assert aborted.audit_path is not None and aborted.audit_path.exists()
    # The grid stopped: only the two development runs were attempted.
    attempts = [message for message in calls if message.startswith("[")]
    assert len(attempts) == 2
    assert not [message for message in calls if message.startswith("validation")]
    assert not [message for message in calls if message.startswith("out-of-sample")]


# -- 17. the original failure survives an audit write error -------------------


def test_original_failure_is_kept_when_the_cli_cannot_write_the_audit(
    tmp_path, monkeypatch, capsys
):
    failure = _abort(monkeypatch)
    monkeypatch.setattr(main_module, "_settings", lambda args: _cli_settings())
    monkeypatch.setattr(
        main_module, "_candles", lambda settings, override: _cli_candles()
    )
    monkeypatch.setattr(main_module, "_record_oos_exposure", lambda *a, **k: None)
    monkeypatch.setattr(main_module, "run_simulation", _raise(failure))

    def failing_write(*_args, **_kwargs):
        raise RefreshAuditError("disk is full", original=failure)

    monkeypatch.setattr(
        main_module, "write_refresh_failure_report", failing_write
    )

    code = main_module.main(
        ["backtest", "--report", str(tmp_path / "backtest.json")]
    )

    captured = capsys.readouterr()
    assert code == 3
    # The original trading failure and the separate save error both survive.
    assert "refresh cancel failure" in captured.err.lower()
    assert "REFRESH_CANCEL_FAILED" in captured.err
    assert "disk is full" in captured.err


def test_build_report_is_pure_and_does_not_need_the_cli(tmp_path, monkeypatch):
    failure = _abort(monkeypatch)
    document = build_refresh_failure_report(failure)
    assert document["status"] == "ABORTED"
    assert document["partial"] is True
    assert document["audit_events"]["all"]
    # Nothing was written by building the document.
    assert not list(tmp_path.iterdir())
