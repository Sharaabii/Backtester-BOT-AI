from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

import pytest

from xauusd_bot.systems.event_ledger import EventLedgerError, EventLedgerWriter


def test_event_ledger_writes_stable_envelopes_and_monotonic_sequences(tmp_path: Path):
    path = tmp_path / "events.jsonl"
    ledger = EventLedgerWriter(path, run_id="run-001", instrument="XAUUSD", fsync_every=2)
    first = ledger.emit(
        "CANDIDATE_EVALUATED",
        occurred_at=datetime(2026, 12, 1, 10, 0),
        source_system="trading",
        line_snapshot_ids={"monthly": "m1", "weekly": "w1"},
        candidate_id="candidate-1",
        decision_id="decision-1",
        payload={"eligible": False, "blockers": ["ALREADY_USED"]},
    )
    second = ledger.emit(
        "ORDER_PLACED",
        occurred_at="2026-12-01T10:01:00+03:30",
        source_system="execution",
        candidate_id="candidate-1",
        decision_id="decision-1",
        order_id="order-1",
        payload={"entry_price": 4000.5},
    )
    ledger.finish("COMPLETED", payload={"trades": 0})

    records = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    assert [item["sequence"] for item in records] == [1, 2, 3]
    assert [item["event_id"] for item in records] == [
        "run-001:000000001", "run-001:000000002", "run-001:000000003"
    ]
    assert first["event_time_utc"].endswith("Z")
    assert first["recorded_at_utc"].endswith("Z")
    assert first["event_time_basis"] == "explicit_event_time"
    assert records[-1]["event_time_basis"] == "recorded_wall_clock"
    assert second["event_time_utc"] == "2026-12-01T06:31:00Z"
    assert records[-1]["event_type"] == "RUN_COMPLETED"
    assert ledger.closed is True
    assert ledger.event_count == 3
    with pytest.raises(EventLedgerError):
        ledger.emit("TOO_LATE", source_system="test")


def test_event_ledger_refuses_to_overwrite_existing_file(tmp_path: Path):
    path = tmp_path / "events.jsonl"
    path.write_text("original\n", encoding="utf-8")
    with pytest.raises(EventLedgerError):
        EventLedgerWriter(path, run_id="run-001", instrument="XAUUSD")
    assert path.read_text(encoding="utf-8") == "original\n"


def test_event_ledger_rejects_non_finite_payload_values(tmp_path: Path):
    ledger = EventLedgerWriter(tmp_path / "events.jsonl", run_id="run-001", instrument="XAUUSD")
    with pytest.raises(ValueError):
        ledger.emit("INVALID", source_system="test", payload={"value": float("nan")})
    ledger.finish("FAILED", payload={"reason": "test"})


def test_event_ledger_resume_appends_without_rewriting_existing_bytes(tmp_path: Path):
    path = tmp_path / "events.jsonl"
    first = EventLedgerWriter(path, run_id="run-001", instrument="XAUUSD")
    first.emit("RUN_QUEUED", source_system="runner")
    first.emit("RUN_STARTED", source_system="runner")
    first.close()
    before = path.read_bytes()

    resumed = EventLedgerWriter.resume(path, run_id="run-001", instrument="XAUUSD")
    resumed.finish("ABANDONED", payload={"reason": "restart"})
    after = path.read_bytes()

    assert after.startswith(before)
    records = [json.loads(line) for line in after.decode("utf-8").splitlines()]
    assert [record["sequence"] for record in records] == [1, 2, 3]
    assert records[-1]["event_type"] == "RUN_ABANDONED"


def test_event_ledger_resume_rejects_wrong_run_or_broken_sequence(tmp_path: Path):
    path = tmp_path / "events.jsonl"
    path.write_text(json.dumps({"schema_version": 1, "run_id": "other", "sequence": 1, "event_id": "other:000000001"}) + "\n", encoding="utf-8")
    with pytest.raises(EventLedgerError):
        EventLedgerWriter.resume(path, run_id="run-001", instrument="XAUUSD")


def test_event_ledger_resume_rejects_instrument_mismatch(tmp_path: Path):
    path = tmp_path / "events.jsonl"
    ledger = EventLedgerWriter(path, run_id="run-001", instrument="XAUUSD")
    ledger.emit("RUN_QUEUED", source_system="runner")
    ledger.close()
    with pytest.raises(EventLedgerError):
        EventLedgerWriter.resume(path, run_id="run-001", instrument="EURUSD")
