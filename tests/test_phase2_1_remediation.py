"""Regression tests for the Phase 2.1 audit-findings remediation.

Covers the three code-level findings:

* **D-1** - ``NOT_AVAILABLE`` / ``NOT_REQUESTED`` must degrade the analysis
  status instead of reporting ``COMPLETED``.
* **D-4** - a ledger that belongs to a different run must not be reported as a
  "mixed run_id", which is a different defect.
* **D-6** - every newly generated artifact carries a numeric ``schema_version``
  while historical documents without it stay readable.

Every fixture is synthetic and lives in ``tmp_path``. No test reads or writes the
real dataset, ``config/default.yaml``, ``reports/``, ``state/`` or ``web_runs/``.
"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime
from pathlib import Path

import pytest

from xauusd_bot.broker import ClosedTrade
from xauusd_bot.systems.advanced_analysis import (
    ANALYSIS_SCHEMA_VERSION,
    AdvancedTradeAnalysisSystem,
    read_event_ledger,
)
from xauusd_bot.systems.analysis_cli import main as analysis_main
from xauusd_bot.systems.event_ledger import EventLedgerWriter
from xauusd_bot.webui.runner import (
    ANALYSIS_STATUS_COMPLETED,
    ANALYSIS_STATUS_DEGRADED,
    ANALYSIS_STATUS_INVALID,
    ANALYSIS_STATUS_UNAVAILABLE,
    analysis_block,
    analysis_warnings,
    classify_analysis_status,
)

RUN_ID = "phase21-run"
BID_ASK_HEADER = (
    "timestamp,bid_open,bid_high,bid_low,bid_close,bid_volume,"
    "ask_open,ask_high,ask_low,ask_close,ask_volume,spread_close"
)
SINGLE_PRICE_HEADER = "date,open,high,low,close"
ANALYZER = AdvancedTradeAnalysisSystem("Asia/Tehran")


# --------------------------------------------------------------------------- #
# Fixtures
# --------------------------------------------------------------------------- #


def make_trade(*, order_id: str = "order-1", net_pnl: float = 4.0) -> ClosedTrade:
    return ClosedTrade(
        order_id=order_id,
        ticket=f"ticket-{order_id}",
        kind="CONFLUENCE",
        candidate_key="CONFLUENCE|M1|W1",
        side="BUY",
        lot_size=0.01,
        entry_price=100.0,
        stop_loss=95.0,
        take_profit=105.0,
        entry_time=datetime(2025, 1, 1, 10, 7),
        exit_time=datetime(2025, 1, 1, 10, 53),
        exit_price=104.0,
        exit_reason="TAKE_PROFIT",
        gross_pnl=net_pnl,
        costs=0.0,
        net_pnl=net_pnl,
        reference_price=100.0,
        cycle_id="2025-01/2025-W01",
        monthly_level_id="M1",
        weekly_level_id="W1",
    )


def write_bid_ask_csv(path: Path, *, spread: float = 0.2) -> Path:
    """Two complete M15 candles inside the fixture trade's lifetime."""
    rows = [
        ("2025-01-01 10:00:00+00:00", 100, 120, 80, 100),
        ("2025-01-01 10:15:00+00:00", 100, 107, 93, 102),
        ("2025-01-01 10:30:00+00:00", 102, 110, 90, 101),
        ("2025-01-01 10:45:00+00:00", 101, 130, 70, 104),
    ]
    with path.open("w", encoding="utf-8", newline="") as handle:
        handle.write(BID_ASK_HEADER + "\n")
        for stamp, opening, high, low, close in rows:
            handle.write(
                f"{stamp},{opening},{high},{low},{close},1,"
                f"{opening + spread},{high + spread},{low + spread},{close + spread},1,{spread}\n"
            )
    return path


def write_single_price_csv(path: Path) -> Path:
    path.write_text(
        SINGLE_PRICE_HEADER
        + "\n2025-01-01 10:15:00,100,107,93,102\n2025-01-01 10:30:00,102,110,90,101\n",
        encoding="utf-8",
    )
    return path


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def completed_ledger(tmp_path: Path) -> tuple[Path, list[dict], dict]:
    """A real, terminated, valid Event Ledger plus its validated records."""
    path = tmp_path / "events.jsonl"
    writer = EventLedgerWriter(path, run_id=RUN_ID, instrument="XAUUSD")
    writer.emit("RUN_STARTED", source_system="runner")
    writer.emit("REPLAY_STARTED", source_system="runner")
    writer.finish("COMPLETED")
    records, integrity = read_event_ledger(
        path, expected_run_id=RUN_ID, expected_instrument="XAUUSD"
    )
    assert integrity["valid"] is True
    return path, records, integrity


def analyzed_document(
    tmp_path: Path,
    *,
    trades: list[ClosedTrade] | None = None,
    execution_data_path: Path | None = None,
    expected_sha256: str | None = None,
) -> dict:
    """A real analysis document built from a valid ledger and real trades."""
    ledger_dir = tmp_path / "ledger"
    ledger_dir.mkdir(parents=True, exist_ok=True)
    _, records, integrity = completed_ledger(ledger_dir)
    return ANALYZER.analyze(
        [make_trade()] if trades is None else trades,
        records,
        run_id=RUN_ID,
        run_status="COMPLETED",
        event_ledger_integrity=integrity,
        execution_data_path=execution_data_path,
        expected_execution_sha256=expected_sha256,
    )


def invalid_integrity() -> dict:
    return {
        "available": True,
        "valid": False,
        "integrity_status": "INCOMPLETE",
        "lifecycle_complete": False,
        "terminal_event": None,
        "terminal_event_present": False,
        "errors": ["Event Ledger has no terminal lifecycle event"],
    }


# --------------------------------------------------------------------------- #
# D-1: status classification
# --------------------------------------------------------------------------- #


def test_verified_measurement_on_a_valid_ledger_is_completed(tmp_path: Path):
    csv_path = write_bid_ask_csv(tmp_path / "XAUUSD_15m.csv")
    document = analyzed_document(
        tmp_path, execution_data_path=csv_path, expected_sha256=sha256(csv_path)
    )

    excursion = document["excursion_analysis"]
    assert excursion["verification_outcome"] == "VERIFIED"
    assert excursion["overall"]["trades_with_measurement"] == 1

    block = analysis_block(document, written=True, error=None)

    assert block["status"] == ANALYSIS_STATUS_COMPLETED
    assert block["warnings"] == []
    assert block["ledger_valid"] is True


def test_not_requested_measurement_is_degraded(tmp_path: Path):
    """No recorded provenance hash: MAE/MFE were never requested (audit D-1)."""
    csv_path = write_bid_ask_csv(tmp_path / "XAUUSD_15m.csv")
    document = analyzed_document(
        tmp_path, execution_data_path=csv_path, expected_sha256=None
    )

    excursion = document["excursion_analysis"]
    assert excursion["verification_outcome"] == "NOT_REQUESTED"
    assert excursion["status"] == "SOURCE_HASH_NOT_IN_PROVENANCE"
    # Unmeasured, never zero.
    assert excursion["per_trade"][0]["mae_price"] is None
    assert excursion["per_trade"][0]["mfe_price"] is None
    assert excursion["overall"]["mae_price"]["average"] is None

    block = analysis_block(document, written=True, error=None)

    assert block["status"] == ANALYSIS_STATUS_DEGRADED
    assert block["ledger_valid"] is True
    assert block["ledger_integrity_status"] == "VALID_COMPLETED"
    assert any("NOT_REQUESTED" in warning for warning in block["warnings"])
    assert any("not measured" in warning for warning in block["warnings"])


def test_not_available_measurement_is_degraded(tmp_path: Path):
    """No execution feed was supplied, so no measurement could be attempted."""
    document = analyzed_document(tmp_path, execution_data_path=None)

    excursion = document["excursion_analysis"]
    assert excursion["verification_outcome"] == "NOT_AVAILABLE"
    assert excursion["status"] == "UNAVAILABLE"
    assert excursion["overall"]["mae_price"]["average"] is None

    block = analysis_block(document, written=True, error=None)

    assert block["status"] == ANALYSIS_STATUS_DEGRADED
    assert block["ledger_valid"] is True
    assert any("NOT_AVAILABLE" in warning for warning in block["warnings"])


def test_no_closed_trades_is_degraded_and_never_a_zero_measurement(tmp_path: Path):
    csv_path = write_bid_ask_csv(tmp_path / "XAUUSD_15m.csv")
    document = analyzed_document(
        tmp_path,
        trades=[],
        execution_data_path=csv_path,
        expected_sha256=sha256(csv_path),
    )

    excursion = document["excursion_analysis"]
    assert excursion["status"] == "NO_CLOSED_TRADES"
    assert excursion["verification_outcome"] == "NOT_AVAILABLE"
    assert excursion["per_trade"] == []
    assert excursion["overall"]["trades_with_measurement"] == 0
    assert excursion["overall"]["mfe_price"]["maximum"] is None

    assert (
        analysis_block(document, written=True, error=None)["status"]
        == ANALYSIS_STATUS_DEGRADED
    )


def test_invalid_ledger_outranks_not_available(tmp_path: Path):
    document = ANALYZER.analyze(
        [make_trade()],
        [],
        run_id=RUN_ID,
        run_status="INCOMPLETE",
        event_ledger_integrity=invalid_integrity(),
        execution_data_path=None,
    )
    assert document["excursion_analysis"]["verification_outcome"] == "NOT_AVAILABLE"

    block = analysis_block(document, written=True, error=None)

    assert block["status"] == ANALYSIS_STATUS_INVALID
    assert block["ledger_valid"] is False
    assert any("INCOMPLETE" in warning for warning in block["warnings"])


def test_invalid_ledger_outranks_a_source_verification_failure(tmp_path: Path):
    csv_path = write_bid_ask_csv(tmp_path / "XAUUSD_15m.csv")
    document = ANALYZER.analyze(
        [make_trade()],
        [],
        run_id=RUN_ID,
        run_status="INCOMPLETE",
        event_ledger_integrity=invalid_integrity(),
        execution_data_path=csv_path,
        expected_execution_sha256="0" * 64,
    )
    assert document["excursion_analysis"]["verification_outcome"] == "FAILED"

    assert (
        analysis_block(document, written=True, error=None)["status"]
        == ANALYSIS_STATUS_INVALID
    )


def test_aborted_run_stays_degraded_and_the_run_status_is_untouched(tmp_path: Path):
    csv_path = write_bid_ask_csv(tmp_path / "XAUUSD_15m.csv")
    document = analyzed_document(
        tmp_path, execution_data_path=csv_path, expected_sha256=sha256(csv_path)
    )

    # The analysis status never reads, rewrites or derives the run's status.
    for run_status in ("COMPLETED", "ABORTED", "FAILED", "ABANDONED"):
        probe = dict(document)
        probe["run_status"] = run_status
        assert (
            classify_analysis_status(probe, written=True, error=None)
            == ANALYSIS_STATUS_COMPLETED
        )
        assert (
            classify_analysis_status(probe, written=True, error=None, partial_run=True)
            == ANALYSIS_STATUS_DEGRADED
        )

    block = analysis_block(
        document, written=True, error=None, partial_run=True
    )
    assert block["status"] == ANALYSIS_STATUS_DEGRADED
    assert block["partial_run"] is True
    assert block["strategy_feedback_enabled"] is False


def test_source_unsupported_is_degraded(tmp_path: Path):
    legacy = write_single_price_csv(tmp_path / "LEGACY.csv")
    document = analyzed_document(
        tmp_path, execution_data_path=legacy, expected_sha256=sha256(legacy)
    )

    excursion = document["excursion_analysis"]
    assert excursion["verification_outcome"] == "SOURCE_UNSUPPORTED"
    assert excursion["per_trade"][0]["mae_price"] is None

    block = analysis_block(document, written=True, error=None)

    assert block["status"] == ANALYSIS_STATUS_DEGRADED
    assert any("SOURCE_UNSUPPORTED" in warning for warning in block["warnings"])


def test_hash_verification_failure_stays_degraded(tmp_path: Path):
    csv_path = write_bid_ask_csv(tmp_path / "XAUUSD_15m.csv")
    document = analyzed_document(
        tmp_path, execution_data_path=csv_path, expected_sha256="0" * 64
    )

    excursion = document["excursion_analysis"]
    assert excursion["status"] == "SOURCE_HASH_MISMATCH"
    assert excursion["verification_outcome"] == "FAILED"
    assert excursion["source_hash_verified"] is False

    block = analysis_block(document, written=True, error=None)

    assert block["status"] == ANALYSIS_STATUS_DEGRADED
    assert block["ledger_valid"] is True
    assert any("FAILED" in warning for warning in block["warnings"])


@pytest.mark.parametrize(
    "outcome, excursion_status",
    [
        ("NOT_AVAILABLE", "UNAVAILABLE"),
        ("NOT_REQUESTED", "SOURCE_HASH_NOT_IN_PROVENANCE"),
        ("SOURCE_UNSUPPORTED", "SOURCE_LACKS_BID_ASK"),
        ("FAILED", "SOURCE_HASH_MISMATCH"),
        ("ERROR", "ANALYSIS_ERROR"),
    ],
)
def test_warning_names_the_actual_verification_outcome(
    outcome: str, excursion_status: str
):
    document = {
        "event_ledger_integrity": {
            "valid": True,
            "integrity_status": "VALID_COMPLETED",
            "errors": [],
        },
        "excursion_analysis": {
            "status": excursion_status,
            "verification_outcome": outcome,
            "reason": "explicit reason text",
        },
    }

    status = classify_analysis_status(document, written=True, error=None)
    warnings = analysis_warnings(document, status)

    assert status == ANALYSIS_STATUS_DEGRADED
    assert len(warnings) == 1
    assert "not measured" in warnings[0]
    assert outcome in warnings[0]
    assert excursion_status in warnings[0]
    assert "explicit reason text" in warnings[0]


def test_warnings_are_silent_only_for_a_completed_analysis():
    document = {
        "event_ledger_integrity": {
            "valid": True,
            "integrity_status": "VALID_COMPLETED",
            "errors": [],
        },
        "excursion_analysis": {
            "status": "COMPLETED",
            "verification_outcome": "VERIFIED",
        },
    }

    assert analysis_warnings(document, ANALYSIS_STATUS_COMPLETED) == []
    assert analysis_warnings(None, ANALYSIS_STATUS_UNAVAILABLE) == []


# --------------------------------------------------------------------------- #
# D-4: run-id diagnostics
# --------------------------------------------------------------------------- #


def append_record(path: Path, sequence: int, run_id: str) -> None:
    record = {
        "schema_version": 1,
        "run_id": run_id,
        "sequence": sequence,
        "event_id": f"{run_id}:{sequence:09d}",
        "event_type": "REPLAY_STARTED",
        "event_time_utc": "2025-01-01T10:00:00Z",
        "recorded_at_utc": "2025-01-01T10:00:00Z",
        "event_time_basis": "explicit_event_time",
        "source_system": "runner",
        "instrument": "XAUUSD",
        "payload": {},
    }
    with path.open("a", encoding="utf-8", newline="") as handle:
        handle.write(json.dumps(record) + "\n")


def test_a_foreign_ledger_is_reported_as_a_run_id_mismatch(tmp_path: Path):
    _, _, _ = completed_ledger(tmp_path)

    records, integrity = read_event_ledger(
        tmp_path / "events.jsonl", expected_run_id="some-other-run"
    )

    joined = " ".join(integrity["errors"])
    assert records == []
    assert integrity["valid"] is False
    assert integrity["integrity_status"] == "CORRUPTED"
    assert "does not match the requested run_id" in joined
    assert "some-other-run" in joined
    # This is not a mixed ledger: no record ever disagreed with an earlier one.
    assert "mixed run_id" not in joined


def test_mixed_run_ids_inside_one_ledger_are_still_reported(tmp_path: Path):
    path, _, _ = completed_ledger(tmp_path)
    append_record(path, 4, "intruding-run")

    records, integrity = read_event_ledger(path, expected_run_id=RUN_ID)

    joined = " ".join(integrity["errors"])
    assert records == []
    assert integrity["valid"] is False
    assert integrity["integrity_status"] == "CORRUPTED"
    assert "mixed run_id" in joined
    assert "intruding-run" in joined


def test_a_matching_ledger_keeps_no_run_id_error(tmp_path: Path):
    _, records, integrity = completed_ledger(tmp_path)

    assert records
    assert integrity["valid"] is True
    assert integrity["run_id"] == RUN_ID
    assert not any("run_id" in error for error in integrity["errors"])


# --------------------------------------------------------------------------- #
# D-6: explicit schema version
# --------------------------------------------------------------------------- #


def test_new_documents_carry_a_numeric_schema_version(tmp_path: Path):
    document = ANALYZER.analyze([make_trade()], [])

    assert isinstance(document["schema_version"], int)
    assert not isinstance(document["schema_version"], bool)
    assert document["schema_version"] == ANALYSIS_SCHEMA_VERSION
    # The method identifier is independent and unchanged.
    assert document["analysis_version"] == "advanced_trade_analysis_v1"


def test_cli_artifact_carries_the_same_schema_version(tmp_path: Path):
    run_dir = tmp_path / RUN_ID
    run_dir.mkdir()
    writer = EventLedgerWriter(
        run_dir / "events.jsonl", run_id=RUN_ID, instrument="XAUUSD"
    )
    writer.emit("RUN_STARTED", source_system="runner")
    writer.finish("COMPLETED")
    csv_path = write_bid_ask_csv(tmp_path / "XAUUSD_15m.csv")
    (run_dir / "report.json").write_text(
        json.dumps(
            {
                "instrument": "XAUUSD",
                "trades": [make_trade().to_dict()],
                "data_sources": {"execution": {"path": str(csv_path), "sha256": sha256(csv_path)}},
            }
        ),
        encoding="utf-8",
    )
    output = tmp_path / "fresh_analysis.json"

    exit_code = analysis_main([str(run_dir), "--output", str(output)])

    assert exit_code == 0
    document = json.loads(output.read_text(encoding="utf-8"))
    assert document["schema_version"] == ANALYSIS_SCHEMA_VERSION
    assert document["analysis_version"] == "advanced_trade_analysis_v1"


def test_web_ui_block_keeps_working_with_a_versioned_document(tmp_path: Path):
    csv_path = write_bid_ask_csv(tmp_path / "XAUUSD_15m.csv")
    document = analyzed_document(
        tmp_path, execution_data_path=csv_path, expected_sha256=sha256(csv_path)
    )

    block = analysis_block(document, written=True, error=None)

    assert block["analysis_version"] == document["analysis_version"]
    assert block["filename"] == "trade_analysis.json"


def test_historical_documents_without_a_schema_version_stay_readable(tmp_path: Path):
    csv_path = write_bid_ask_csv(tmp_path / "XAUUSD_15m.csv")
    document = analyzed_document(
        tmp_path, execution_data_path=csv_path, expected_sha256=sha256(csv_path)
    )
    historical = {
        key: value for key, value in document.items() if key != "schema_version"
    }
    # An older artifact also lacks the newer integrity shape in some cases.
    historical["event_ledger_integrity"] = {"valid": True, "integrity_status": "VALID_COMPLETED"}

    block = analysis_block(historical, written=True, error=None)

    assert block["status"] == ANALYSIS_STATUS_COMPLETED
    assert block["ledger_valid"] is True
    assert block["warnings"] == []
