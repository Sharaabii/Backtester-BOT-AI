"""API and server tests: routing, validation, security, lifecycle, exports.

Each test starts a real ``WebUIServer`` on an ephemeral loopback port and talks
to it over HTTP, so routing, headers and JSON shapes are exercised end to end.
"""

from __future__ import annotations

import json
import threading
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace

import pytest

from xauusd_bot.webui.runner import BacktestRunner
from xauusd_bot.webui.server import MAX_BODY_BYTES, WebUIServer
from xauusd_bot.webui.store import RunStore

from webui_fakes import (
    DATASET_NAME,
    FakeProject,
    FakeResult,
    http,
    json_body,
    make_engine,
    make_project,
)


@dataclass
class Api:
    base: str
    server: WebUIServer
    runner: BacktestRunner
    engine: object
    project: FakeProject


def start_api(project: FakeProject, **engine_kwargs) -> tuple[Api, threading.Thread]:
    engine = make_engine(**engine_kwargs)
    runner = BacktestRunner(
        RunStore(project.runs_root),
        project.root,
        config_path=project.config_path,
        engine=engine.adapter,
    )
    server = WebUIServer(("127.0.0.1", 0), runner=runner)
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{server.server_address[1]}"
    return Api(base=base, server=server, runner=runner, engine=engine, project=project), thread


@pytest.fixture()
def project(tmp_path: Path) -> FakeProject:
    return make_project(tmp_path)


@pytest.fixture()
def api(project: FakeProject):
    instance, thread = start_api(project)
    yield instance
    instance.server.shutdown()
    instance.server.server_close()
    thread.join(timeout=5)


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
        "label": "api test",
    }
    body.update(overrides)
    return body


def complete_run(api: Api, **overrides) -> str:
    status, _headers, raw = http(
        f"{api.base}/api/runs", method="POST", body=payload(**overrides)
    )
    assert status == 202, raw
    run_id = json_body(raw)["run"]["run_id"]
    assert api.runner.wait_for_idle(30)
    return run_id


# -- 1. binding ---------------------------------------------------------------


def test_server_refuses_non_loopback_bind(project: FakeProject):
    engine = make_engine()
    runner = BacktestRunner(
        RunStore(project.runs_root), project.root, config_path=project.config_path, engine=engine.adapter
    )
    with pytest.raises(ValueError):
        WebUIServer(("0.0.0.0", 0), runner=runner)
    with pytest.raises(ValueError):
        WebUIServer(("192.168.1.10", 0), runner=runner)


def test_server_binds_to_loopback_only(api: Api):
    assert api.server.server_address[0] == "127.0.0.1"
    status, _headers, raw = http(f"{api.base}/api/health")
    assert status == 200
    body = json_body(raw)
    assert body["ok"] is True
    assert body["loopback_only"] is True


def test_other_host_headers_are_refused(api: Api):
    status, _headers, raw = http(f"{api.base}/api/health", headers={"Host": "evil.example"})
    assert status == 400
    assert json_body(raw)["error"]["code"] == "invalid_host"


# -- 2. bootstrap and static --------------------------------------------------


def test_bootstrap_lists_the_dataset_and_unresolved_confluence(api: Api):
    status, _headers, raw = http(f"{api.base}/api/bootstrap")
    assert status == 200
    body = json_body(raw)
    assert [item["name"] for item in body["datasets"]] == [DATASET_NAME]
    assert body["confluence"]["confluence_tolerance_pips"] is None
    assert body["pip_value"] == pytest.approx(0.1)
    assert body["broker_profile"]["simulation_only"] is True
    assert body["broker_profile"]["profile_status"] == "HYPOTHETICAL_NOT_BROKER_VERIFIED"
    assert body["oos_exposure_count"] == 0


def test_static_assets_are_served_and_unknown_paths_are_not(api: Api):
    status, headers, raw = http(f"{api.base}/")
    assert status == 200
    assert "text/html" in headers["Content-Type"]
    assert b"Backtest Terminal" in raw
    assert http(f"{api.base}/app.js")[0] == 200
    assert http(f"{api.base}/styles.css")[0] == 200
    assert http(f"{api.base}/favicon.svg")[0] == 200
    assert http(f"{api.base}/../../etc/passwd")[0] == 404
    assert http(f"{api.base}/api/nope")[0] == 404


def test_broker_profile_get_save_and_validation(api: Api):
    status, _headers, raw = http(f"{api.base}/api/broker-profile")
    assert status == 200
    profile = json_body(raw)
    assert profile["simulation_only"] is True
    profile["profile_name"] = "Test simulated broker"
    profile["account"]["initial_balance"] = 12500
    status, _headers, raw = http(
        f"{api.base}/api/broker-profile",
        method="POST",
        body=profile,
    )
    assert status == 200
    saved = json_body(raw)["broker_profile"]
    assert saved["account"]["initial_balance"] == 12500
    assert api.runner.get_broker_profile()["profile_name"] == "Test simulated broker"

    profile["session"]["timezone"] = "Invalid/Zone"
    status, _headers, raw = http(
        f"{api.base}/api/broker-profile",
        method="POST",
        body=profile,
    )
    assert status == 400


# -- 3. validation over HTTP --------------------------------------------------


def test_preview_returns_the_effective_settings(api: Api):
    status, _headers, raw = http(f"{api.base}/api/preview", method="POST", body=payload())
    assert status == 200
    review = json_body(raw)["review"]
    assert review["stop_loss_dollars"] == pytest.approx(6.0)
    assert review["stop_loss_pips"] == pytest.approx(60.0)
    assert review["confluence_entry_reference"] is None
    assert review["experimental"] is True
    assert review["broker_profile_status"] == "HYPOTHETICAL_NOT_BROKER_VERIFIED"
    assert review["research_governance"]["overlaps_official_oos"] is False
    # Reviewing never creates a run.
    assert api.runner.store.list_runs() == []


def test_preview_reports_missing_confluence_values(api: Api):
    body = payload(confluence_tolerance_pips=None)
    status, _headers, raw = http(f"{api.base}/api/preview", method="POST", body=body)
    assert status == 400
    error = json_body(raw)["error"]
    assert error["code"] == "invalid_request"
    assert set(error["fields"]) == {"confluence_tolerance_pips"}


@pytest.mark.parametrize(
    "overrides",
    [
        {"stop_loss": 0},
        {"start": "2024-05-01", "end": "2024-01-01"},
        {"dataset": "missing.csv"},
        {"confluence_tolerance_pips": "wide"},
    ],
)
def test_invalid_requests_are_rejected(api: Api, overrides: dict[str, object]):
    status, _headers, raw = http(f"{api.base}/api/runs", method="POST", body=payload(**overrides))
    assert status == 400
    assert json_body(raw)["error"]["code"] == "invalid_request"


def test_invalid_json_and_oversized_bodies_are_rejected(api: Api):
    status, _headers, raw = http(
        f"{api.base}/api/runs",
        method="POST",
        raw_body=b"{not json",
        headers={"Content-Type": "application/json"},
    )
    assert status == 400
    assert json_body(raw)["error"]["code"] == "invalid_json"

    status, _headers, raw = http(
        f"{api.base}/api/runs",
        method="POST",
        raw_body=b"x" * (MAX_BODY_BYTES + 16),
        headers={"Content-Type": "application/json"},
    )
    assert status == 413
    assert json_body(raw)["error"]["code"] == "body_too_large"


def test_cross_origin_submission_is_refused(api: Api):
    status, _headers, raw = http(
        f"{api.base}/api/runs",
        method="POST",
        body=payload(),
        headers={"Origin": "http://evil.example"},
    )
    assert status == 403
    assert json_body(raw)["error"]["code"] == "invalid_origin"
    assert api.runner.store.list_runs() == []


def test_unsupported_methods_are_rejected(api: Api):
    status, _headers, raw = http(f"{api.base}/api/runs", method="DELETE")
    assert status == 405
    assert json_body(raw)["error"]["code"] == "method_not_allowed"
    status, _headers, _raw = http(f"{api.base}/api/overview", method="POST", body={})
    assert status == 405


# -- 4. run lifecycle over HTTP ----------------------------------------------


def test_full_run_lifecycle_and_result_endpoints(api: Api):
    run_id = complete_run(api)

    status, _headers, raw = http(f"{api.base}/api/runs")
    assert status == 200
    rows = json_body(raw)["runs"]
    assert [row["run_id"] for row in rows] == [run_id]
    row = rows[0]
    assert row["status"] == "COMPLETED"
    assert row["buy_trades"] == 2
    assert row["sell_trades"] == 1
    assert row["stop_loss"] == pytest.approx(6.0)
    assert row["confluence"]["tolerance_pips"] == pytest.approx(25.0)

    status, _headers, raw = http(f"{api.base}/api/runs/{run_id}")
    assert status == 200
    detail = json_body(raw)
    assert detail["status"] == "COMPLETED"
    assert detail["has_report"] is True
    assert detail["live"] is None

    status, headers, raw = http(f"{api.base}/api/runs/{run_id}/report")
    assert status == 200
    assert "application/json" in headers["Content-Type"]
    report = json_body(raw)
    assert len(report["trades"]) == 3
    by_side = {"BUY": 0, "SELL": 0}
    for trade in report["trades"]:
        by_side[str(trade["side"]).upper()] += 1
    assert by_side == {"BUY": 2, "SELL": 1}
    assert detail["summary"]["buy_trades"] == by_side["BUY"]
    assert detail["summary"]["sell_trades"] == by_side["SELL"]


def test_exports_are_served_from_the_run_directory(api: Api):
    run_id = complete_run(api)

    for name, content_type in (
        ("report.json", "application/json"),
        ("trades.csv", "text/csv"),
        ("equity.csv", "text/csv"),
        ("events.jsonl", "application/x-ndjson"),
        ("trade_analysis.json", "application/json"),
    ):
        status, headers, raw = http(f"{api.base}/api/runs/{run_id}/export/{name}")
        assert status == 200, name
        assert content_type in headers["Content-Type"]
        assert headers["Content-Disposition"] == f'attachment; filename="{run_id}-{name}"'
        assert raw

    status, _headers, raw = http(f"{api.base}/api/runs/{run_id}/export/equity.csv")
    assert raw.decode("utf-8").startswith("time,balance,equity")


def test_overview_totals_match_the_stored_runs(api: Api):
    complete_run(api)
    complete_run(api, label="second")

    status, _headers, raw = http(f"{api.base}/api/overview")
    assert status == 200
    body = json_body(raw)
    totals = body["totals"]
    assert totals["total"] == 2
    assert totals["completed"] == 2
    assert totals["failed"] == 0
    assert totals["buy_trades"] == 4
    assert totals["sell_trades"] == 2
    assert totals["net_profit"] == pytest.approx(7.5)
    assert body["latest"]["status"] == "COMPLETED"
    assert body["trade_count_definition"].startswith("Closed trades only.")


def test_history_filters_are_applied(api: Api):
    complete_run(api, label="first", stop_loss=6.0)
    complete_run(api, label="second", stop_loss=3.0)

    status, _headers, raw = http(f"{api.base}/api/runs?status=COMPLETED")
    assert status == 200
    assert json_body(raw)["count"] == 2

    status, _headers, raw = http(f"{api.base}/api/runs?status=FAILED")
    assert json_body(raw)["count"] == 0

    status, _headers, raw = http(f"{api.base}/api/runs?dataset=other.csv")
    assert json_body(raw)["count"] == 0


def test_a_second_submission_while_running_is_conflict(project: FakeProject):
    gate = threading.Event()
    api, thread = start_api(project, gate=gate)
    try:
        status, _headers, raw = http(f"{api.base}/api/runs", method="POST", body=payload())
        assert status == 202
        first = json_body(raw)["run"]["run_id"]
        assert api.engine.wait_for_run_start(10)

        status, _headers, raw = http(f"{api.base}/api/runs", method="POST", body=payload(label="second"))
        assert status == 409
        error = json_body(raw)["error"]
        assert error["code"] == "run_in_progress"
        assert error["active_run_id"] == first

        # The server stays responsive while the worker is busy.
        status, _headers, raw = http(f"{api.base}/api/health", timeout=5)
        assert status == 200
        assert json_body(raw)["active_run"]["run_id"] == first
        status, _headers, raw = http(f"{api.base}/api/runs/{first}", timeout=5)
        assert status == 200
        assert json_body(raw)["live"]["stage"] in {
            "queued",
            "loading_dataset",
            "preparing_levels",
            "running_backtest",
        }

        gate.set()
        assert api.runner.wait_for_idle(30)
        # Reconnecting after the run finished returns the stored result.
        status, _headers, raw = http(f"{api.base}/api/runs/{first}")
        assert json_body(raw)["status"] == "COMPLETED"
    finally:
        gate.set()
        api.server.shutdown()
        api.server.server_close()
        thread.join(timeout=5)


def test_a_failed_run_is_visible_over_http(project: FakeProject):
    api, thread = start_api(project, error=RuntimeError("synthetic failure"))
    try:
        status, _headers, raw = http(f"{api.base}/api/runs", method="POST", body=payload())
        assert status == 202
        run_id = json_body(raw)["run"]["run_id"]
        assert api.runner.wait_for_idle(30)

        status, _headers, raw = http(f"{api.base}/api/runs/{run_id}")
        detail = json_body(raw)
        assert detail["status"] == "FAILED"
        assert "synthetic failure" in detail["error"]
        assert detail["has_report"] is False

        status, _headers, raw = http(f"{api.base}/api/overview")
        assert json_body(raw)["totals"]["failed"] == 1
    finally:
        api.server.shutdown()
        api.server.server_close()
        thread.join(timeout=5)


# -- 5. path traversal and unknown artifacts ---------------------------------


@pytest.mark.parametrize(
    "suffix",
    [
        "..%2F..%2Fetc%2Freport.json",
        "..%5C..%5Cwindows%5Cwin.ini",
        "not-a-run",
        "20261122T150000Z-deadbeef",
    ],
)
def test_unknown_or_traversing_run_ids_are_refused(api: Api, suffix: str):
    status, _headers, raw = http(f"{api.base}/api/runs/{suffix}/report")
    assert status in {400, 404}
    assert json_body(raw)["error"]["code"] in {"invalid_run_id", "not_found"}


@pytest.mark.parametrize(
    "name",
    ["..%2Fmeta.json", "meta.json", "arbitrary.json", "..%2F..%2Freport.json"],
)
def test_only_known_exports_can_be_downloaded(api: Api, name: str):
    run_id = complete_run(api)
    status, _headers, raw = http(f"{api.base}/api/runs/{run_id}/export/{name}")
    assert status == 400
    assert json_body(raw)["error"]["code"] == "invalid_artifact"


def test_missing_report_is_not_found(api: Api):
    status, _headers, raw = http(f"{api.base}/api/runs", method="POST", body=payload())
    run_id = json_body(raw)["run"]["run_id"]
    assert api.runner.wait_for_idle(30)
    # Remove the stored report to emulate an interrupted write.
    (api.project.runs_root / run_id / "report.json").unlink()
    status, _headers, raw = http(f"{api.base}/api/runs/{run_id}/report")
    assert status == 404
    assert json_body(raw)["error"]["code"] == "not_found"


# -- 6. compare ---------------------------------------------------------------


def test_compare_highlights_configuration_differences(api: Api):
    first = complete_run(api, label="a", stop_loss=6.0, take_profit=6.0)
    second = complete_run(api, label="b", stop_loss=3.0, take_profit=9.0)

    status, _headers, raw = http(f"{api.base}/api/compare?ids={first},{second}")
    assert status == 200
    body = json_body(raw)
    assert [row["run_id"] for row in body["runs"]] == [first, second]
    differing = {item["key"] for item in body["differences"]}
    assert {"stop_loss", "take_profit"} <= differing
    assert body["identical_settings"] is False
    assert "nothing is ranked" in body["note"].lower()

    status, headers, raw = http(f"{api.base}/api/compare?ids={first},{second}&format=csv")
    assert status == 200
    assert "text/csv" in headers["Content-Type"]
    lines = raw.decode("utf-8").strip().splitlines()
    assert lines[0].startswith("run_id,")
    assert len(lines) == 3
    assert first in lines[1] and second in lines[2]


def test_compare_requires_known_runs(api: Api):
    status, _headers, raw = http(f"{api.base}/api/compare?ids=")
    assert status == 400
    status, _headers, raw = http(f"{api.base}/api/compare?ids=20260101T000000Z-deadbeef")
    assert status == 400
    assert "unknown runs" in json_body(raw)["error"]["fields"]["ids"]


# -- 7. restart behaviour -----------------------------------------------------


def test_abandoned_run_is_shown_as_incomplete(project: FakeProject):
    api, thread = start_api(project)
    try:
        status, _headers, raw = http(f"{api.base}/api/runs", method="POST", body=payload())
        run_id = json_body(raw)["run"]["run_id"]
        assert api.runner.wait_for_idle(30)
        api.runner.store.update_run_meta(
            run_id,
            {
                "status": "ABANDONED",
                "error": "the server restarted while this run was active",
                "summary": {"complete": False, "status": "ABANDONED", "trades_complete": False},
            },
        )
        status, _headers, raw = http(f"{api.base}/api/runs/{run_id}")
        detail = json_body(raw)
        assert detail["status"] == "ABANDONED"
        assert detail["summary"]["complete"] is False
        assert detail["has_report"] is True  # the stored report is still readable
    finally:
        api.server.shutdown()
        api.server.server_close()
        thread.join(timeout=5)


# -- 8. browser contract ------------------------------------------------------


def test_index_declares_the_views_the_api_serves(api: Api):
    _status, _headers, raw = http(f"{api.base}/")
    html = raw.decode("utf-8")
    for marker in ("Dashboard", "Manual Backtest", "History", "Compare", "Settings"):
        assert marker in html
    _status, _headers, script = http(f"{api.base}/app.js")
    source = script.decode("utf-8")
    assert 'const API = "/api"' in source
    assert "${API}/overview" in source
    assert "${API}/runs" in source
    assert "${API}/compare" in source
    # Run identifiers are always URL-encoded before they reach a path.
    assert "encodeURIComponent(runId)" in source


# -- 9. manual-backtest UI audit regression -----------------------------------


def test_manual_page_has_a_persistent_run_backtest_control(api: Api):
    _status, _headers, script = http(f"{api.base}/app.js")
    source = script.decode("utf-8")
    # The Run Backtest control must exist and be rendered in the form actions,
    # not only after a successful review.
    assert '"Run Backtest"' in source
    assert 'const runButton = h("button", { class: "btn btn-primary", type: "button", disabled: true }, "Run Backtest")' in source
    assert 'reviewButton, runButton' in source


def test_run_button_disabled_reasons_are_explained(api: Api):
    _status, _headers, script = http(f"{api.base}/app.js")
    source = script.decode("utf-8")
    assert "setRunDisabled" in source
    assert "setRunEnabled" in source
    assert "Review the configuration before running." in source
    assert "Configuration changed; review again." in source
    assert "Fix the highlighted fields, then review again." in source


def test_review_does_not_submit_a_run(api: Api):
    # /api/preview validates and returns a review; it never creates a run.
    before = http(f"{api.base}/api/runs")[2]
    before_count = json.loads(before)["count"]
    status, _headers, raw = http(f"{api.base}/api/preview", method="POST", body=payload())
    assert status == 200
    assert json.loads(raw)["valid"] is True
    after_count = json.loads(http(f"{api.base}/api/runs")[2])["count"]
    assert after_count == before_count


def test_split_warning_is_data_driven_not_hardcoded(api: Api):
    _status, _headers, script = http(f"{api.base}/app.js")
    source = script.decode("utf-8")
    # The warning must be built from bootstrap periods and dataset metadata,
    # not from a literal date.
    assert "bootstrap.periods" in source
    assert "out_of_sample" in source
    assert "chosen.last_date" in source
    assert "2026-01-30" not in source


def test_bootstrap_exposes_research_periods_and_dataset_range(api: Api):
    _status, _headers, raw = http(f"{api.base}/api/bootstrap")
    body = json.loads(raw)
    periods = body["periods"]
    for key in ("development", "validation", "out_of_sample"):
        assert key in periods
        assert isinstance(periods[key], list) and len(periods[key]) == 2
    dataset = body["datasets"][0]
    assert "first_date" in dataset and "last_date" in dataset
    assert dataset["last_date"] >= dataset["first_date"]
    assert dataset["timezone"] == "UTC source; displayed in Asia/Tehran"


def test_manual_range_is_distinct_from_research_splits_in_ui(api: Api):
    _status, _headers, script = http(f"{api.base}/app.js")
    source = script.decode("utf-8")
    assert "independent of the Development / Validation / Out of Sample research partitions" in source


# -- 9. analysis status (D6) --------------------------------------------------


def test_analysis_status_is_exposed_over_http(api: Api):
    run_id = complete_run(api)

    status, _headers, raw = http(f"{api.base}/api/runs/{run_id}")
    assert status == 200
    detail = json_body(raw)
    assert detail["status"] == "COMPLETED"
    # The fake engine records no execution-dataset SHA-256, so MAE/MFE are
    # NOT_REQUESTED and the analysis is degraded while the run stays COMPLETED.
    assert detail["summary"]["advanced_trade_analysis_status"] == "DEGRADED"
    assert detail["summary"]["advanced_trade_analysis_warnings"]
    assert detail["artifacts"]["trade_analysis"] == "trade_analysis.json"

    status, headers, body = http(f"{api.base}/api/runs/{run_id}/export/trade_analysis.json")
    assert status == 200
    assert headers.get("Content-Type", headers.get("content-type", "")).startswith(
        "application/json"
    )
    document = json_body(body)
    assert document["event_ledger_integrity"]["integrity_status"] == "VALID_COMPLETED"
    assert document["strategy_feedback_enabled"] is False


def test_unregistered_analysis_artifact_is_not_downloadable(api: Api):
    run_id = complete_run(api)
    directory = api.project.runs_root / run_id
    meta_path = directory / "meta.json"
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    meta["artifacts"].pop("trade_analysis")
    meta_path.write_text(json.dumps(meta), encoding="utf-8")
    # The file still exists on disk; it must not be served because the run never
    # registered it as a published artifact.
    assert (directory / "trade_analysis.json").is_file()

    status, _headers, _body = http(
        f"{api.base}/api/runs/{run_id}/export/trade_analysis.json"
    )

    assert status == 404


def test_run_status_survives_an_invalid_analysis_in_the_api(
    api: Api, monkeypatch: pytest.MonkeyPatch
):
    import xauusd_bot.webui.runner as runner_module

    real_reader = runner_module.read_event_ledger

    def incomplete_reader(path, **kwargs):
        real_reader(path, **kwargs)
        return [], {
            "available": True,
            "valid": False,
            "integrity_status": "INCOMPLETE",
            "lifecycle_complete": False,
            "event_count": 2,
            "terminal_event": None,
            "terminal_event_present": False,
            "errors": ["Event Ledger has no terminal lifecycle event"],
        }

    monkeypatch.setattr(runner_module, "read_event_ledger", incomplete_reader)
    run_id = complete_run(api)

    status, _headers, raw = http(f"{api.base}/api/runs/{run_id}")
    assert status == 200
    detail = json_body(raw)
    assert detail["status"] == "COMPLETED"
    assert detail["summary"]["advanced_trade_analysis_status"] == "INVALID"
    assert detail["summary"]["advanced_trade_analysis_warnings"]

    status, _headers, raw = http(f"{api.base}/api/overview")
    assert status == 200
    assert json_body(raw)["totals"]["completed"] == 1
