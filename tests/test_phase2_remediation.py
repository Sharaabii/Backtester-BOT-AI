"""Regression tests for the Phase 2 remediation (audit findings D1-D9).

Every fixture here is synthetic and lives in ``tmp_path``. No test reads or writes
the real dataset, ``config/default.yaml``, ``reports/``, ``state/`` or
``web_runs/``.
"""

from __future__ import annotations

import hashlib
import json
import shutil
import subprocess
from datetime import datetime
from pathlib import Path

import pytest

from xauusd_bot.broker import ClosedTrade
from xauusd_bot.systems.advanced_analysis import (
    AdvancedAnalysisError,
    AdvancedTradeAnalysisSystem,
    read_event_ledger,
)
from xauusd_bot.systems.analysis_cli import (
    EXIT_ANALYSIS_FAILURE,
    EXIT_INVALID_INPUT,
    EXIT_LEDGER_INTEGRITY,
    EXIT_OK,
    EXIT_SOURCE_VERIFICATION,
    main as analysis_main,
)
from xauusd_bot.systems.event_ledger import EventLedgerWriter

RUN_ID = "remediation-run"
BID_ASK_HEADER = (
    "timestamp,bid_open,bid_high,bid_low,bid_close,bid_volume,"
    "ask_open,ask_high,ask_low,ask_close,ask_volume,spread_close"
)
SINGLE_PRICE_HEADER = "date,open,high,low,close"
ANALYZER = AdvancedTradeAnalysisSystem("Asia/Tehran")


# --------------------------------------------------------------------------- #
# Fixtures
# --------------------------------------------------------------------------- #


def make_trade(
    *,
    order_id: str = "order-1",
    side: str = "BUY",
    net_pnl: float = 4.0,
    gross_pnl: float | None = None,
    costs: float = 0.0,
    entry_time: datetime | None = None,
    exit_time: datetime | None = None,
    monthly: str | None = "M1",
    weekly: str | None = "W1",
) -> ClosedTrade:
    gross = float(net_pnl) + float(costs) if gross_pnl is None else float(gross_pnl)
    return ClosedTrade(
        order_id=order_id,
        ticket=f"ticket-{order_id}",
        kind="CONFLUENCE",
        candidate_key="CONFLUENCE|M1|W1",
        side=side,
        lot_size=0.01,
        entry_price=100.0,
        stop_loss=95.0,
        take_profit=105.0,
        entry_time=entry_time or datetime(2025, 1, 1, 10, 7),
        exit_time=exit_time or datetime(2025, 1, 1, 10, 53),
        exit_price=104.0 if net_pnl >= 0 else 96.0,
        exit_reason="TAKE_PROFIT" if net_pnl >= 0 else "STOP_LOSS",
        gross_pnl=gross,
        costs=costs,
        net_pnl=net_pnl,
        reference_price=100.0,
        cycle_id="2025-01/2025-W01",
        monthly_level_id=monthly,
        weekly_level_id=weekly,
    )


def write_bid_ask_csv(
    path: Path,
    rows: list[tuple[str, float, float, float, float]] | None = None,
    *,
    spread: float = 0.2,
) -> Path:
    rows = rows or [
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


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def append_record(
    path: Path, sequence: int, event_type: str, *, run_id: str = RUN_ID
) -> None:
    """Append a structurally valid record, bypassing the writer's own guards."""
    record = {
        "schema_version": 1,
        "run_id": run_id,
        "sequence": sequence,
        "event_id": f"{run_id}:{sequence:09d}",
        "event_type": event_type,
        "event_time_utc": "2025-01-01T10:00:00Z",
        "recorded_at_utc": "2025-01-01T10:00:00Z",
        "event_time_basis": "explicit_event_time",
        "source_system": "runner",
        "instrument": "XAUUSD",
        "payload": {},
    }
    with path.open("a", encoding="utf-8", newline="") as handle:
        handle.write(json.dumps(record) + "\n")


def write_ledger(path: Path, terminal: str | None = "COMPLETED", *, records: int = 2) -> Path:
    writer = EventLedgerWriter(path, run_id=RUN_ID, instrument="XAUUSD")
    for index in range(records):
        writer.emit("RUN_STARTED" if index == 0 else "REPLAY_STARTED", source_system="runner")
    if terminal is None:
        writer.close()
    else:
        writer.finish(terminal)
    return path


def write_run_directory(
    root: Path,
    *,
    ledger: str = "completed",
    execution: Path | None = None,
    record_source: bool = True,
    metadata_status: str | None = None,
    trades: list[ClosedTrade] | None = None,
) -> Path:
    run_dir = root / RUN_ID
    run_dir.mkdir(parents=True, exist_ok=True)
    event_path = run_dir / "events.jsonl"
    if ledger == "completed":
        write_ledger(event_path, "COMPLETED")
    elif ledger == "aborted":
        write_ledger(event_path, "ABORTED")
    elif ledger == "empty":
        event_path.write_bytes(b"")
    elif ledger == "unterminated":
        write_ledger(event_path, None)
    elif ledger == "truncated":
        write_ledger(event_path, "COMPLETED")
        with event_path.open("a", encoding="utf-8") as handle:
            handle.write('{"broken":')
    elif ledger == "missing":
        pass
    else:  # pragma: no cover - defensive
        raise AssertionError(f"unknown ledger fixture {ledger}")

    document: dict[str, object] = {
        "instrument": "XAUUSD",
        "trades": [trade.to_dict() for trade in (trades if trades is not None else [make_trade()])],
    }
    if execution is not None:
        execution_entry: dict[str, object] = {"path": str(execution)}
        if record_source:
            execution_entry["sha256"] = sha256(execution)
        document["data_sources"] = {"execution": execution_entry}
    (run_dir / "report.json").write_text(json.dumps(document), encoding="utf-8")
    if metadata_status is not None:
        (run_dir / "meta.json").write_text(
            json.dumps({"status": metadata_status}), encoding="utf-8"
        )
    return run_dir


# --------------------------------------------------------------------------- #
# D1 - Event Ledger lifecycle integrity
# --------------------------------------------------------------------------- #


def test_d1_zero_byte_ledger_is_invalid(tmp_path: Path):
    path = tmp_path / "events.jsonl"
    path.write_bytes(b"")

    records, integrity = read_event_ledger(path, expected_run_id=RUN_ID)

    assert records == []
    assert integrity["valid"] is False
    assert integrity["integrity_status"] == "EMPTY"
    assert integrity["lifecycle_complete"] is False
    assert any("no records" in error for error in integrity["errors"])


def test_d1_ledger_with_no_records_is_invalid(tmp_path: Path):
    path = tmp_path / "events.jsonl"
    write_ledger(path, None, records=0)

    records, integrity = read_event_ledger(path)

    assert records == []
    assert integrity["valid"] is False
    assert integrity["integrity_status"] == "EMPTY"
    assert integrity["event_count"] == 0


def test_d1_single_non_terminal_record_is_incomplete(tmp_path: Path):
    path = tmp_path / "events.jsonl"
    write_ledger(path, None, records=1)

    records, integrity = read_event_ledger(path)

    assert records == []
    assert integrity["valid"] is False
    assert integrity["integrity_status"] == "INCOMPLETE"
    assert integrity["terminal_event_present"] is False
    assert integrity["errors"] and "terminal lifecycle event" in integrity["errors"][0]


def test_d1_records_ending_without_terminal_event_are_incomplete(tmp_path: Path):
    path = tmp_path / "events.jsonl"
    write_ledger(path, None, records=5)

    records, integrity = read_event_ledger(path)

    assert records == []
    assert integrity["valid"] is False
    assert integrity["integrity_status"] == "INCOMPLETE"
    assert integrity["event_count"] == 5


def test_d1_completed_terminal_event_is_valid(tmp_path: Path):
    path = tmp_path / "events.jsonl"
    write_ledger(path, "COMPLETED")

    records, integrity = read_event_ledger(path)

    assert records, "a terminated valid ledger must yield its records"
    assert integrity["valid"] is True
    assert integrity["integrity_status"] == "VALID_COMPLETED"
    assert integrity["lifecycle_complete"] is True
    assert integrity["terminal_event"] == "RUN_COMPLETED"
    assert integrity["terminal_event_sequence"] == integrity["event_count"]
    assert records[-1]["event_type"] == "RUN_COMPLETED"


def test_d1_aborted_terminal_event_is_valid(tmp_path: Path):
    path = tmp_path / "events.jsonl"
    write_ledger(path, "ABORTED")

    records, integrity = read_event_ledger(path)

    assert records, "an aborted run stays analysable"
    assert integrity["valid"] is True
    assert integrity["integrity_status"] == "VALID_ABORTED"
    assert integrity["terminal_event"] == "RUN_ABORTED"


def test_d1_failed_and_abandoned_terminals_are_valid_and_distinct(tmp_path: Path):
    for terminal, expected in (("FAILED", "VALID_FAILED"), ("ABANDONED", "VALID_ABANDONED")):
        path = tmp_path / f"{terminal}.jsonl"
        write_ledger(path, terminal)
        records, integrity = read_event_ledger(path)
        assert integrity["valid"] is True
        assert integrity["integrity_status"] == expected
        assert records


def test_d1_duplicate_terminal_event_is_corrupt(tmp_path: Path):
    path = tmp_path / "events.jsonl"
    write_ledger(path, "COMPLETED")
    append_record(path, 4, "RUN_COMPLETED")

    records, integrity = read_event_ledger(path)

    assert records == []
    assert integrity["valid"] is False
    assert integrity["integrity_status"] == "CORRUPTED"
    assert any("duplicate terminal event" in error for error in integrity["errors"])


def test_d1_event_after_terminal_event_is_corrupt(tmp_path: Path):
    path = tmp_path / "events.jsonl"
    write_ledger(path, "COMPLETED")
    append_record(path, 4, "REPLAY_COMPLETED")

    records, integrity = read_event_ledger(path)

    assert records == []
    assert integrity["valid"] is False
    assert integrity["integrity_status"] == "CORRUPTED"
    assert any("after terminal event" in error for error in integrity["errors"])


def test_d1_truncated_final_record_is_corrupt(tmp_path: Path):
    path = tmp_path / "events.jsonl"
    write_ledger(path, None)
    with path.open("a", encoding="utf-8") as handle:
        handle.write('{"broken":')

    records, integrity = read_event_ledger(path)

    assert records == []
    assert integrity["valid"] is False
    assert integrity["integrity_status"] == "CORRUPTED"
    assert "incomplete final JSONL record" in integrity["errors"][0]


def test_d1_sequence_and_identity_validation_still_enforced(tmp_path: Path):
    sequence_path = tmp_path / "sequence.jsonl"
    write_ledger(sequence_path, "COMPLETED")
    lines = sequence_path.read_text(encoding="utf-8").splitlines()
    tampered = json.loads(lines[1])
    tampered["sequence"] = 5
    lines[1] = json.dumps(tampered)
    sequence_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    records, integrity = read_event_ledger(sequence_path)
    assert records == []
    assert integrity["valid"] is False
    assert any("sequence" in error for error in integrity["errors"])

    identity_path = tmp_path / "identity.jsonl"
    write_ledger(identity_path, "COMPLETED")
    records, integrity = read_event_ledger(identity_path, expected_run_id="another-run")
    assert records == []
    assert integrity["valid"] is False
    assert any("run_id" in error for error in integrity["errors"])


def test_d1_incomplete_ledger_is_never_reported_valid(tmp_path: Path):
    """The audit's core defect: an unterminated ledger appeared valid."""
    for kind, expected_status in (
        ("empty", "EMPTY"),
        ("unterminated", "INCOMPLETE"),
        ("truncated", "CORRUPTED"),
    ):
        path = tmp_path / f"{kind}.jsonl"
        if kind == "empty":
            path.write_bytes(b"")
        elif kind == "unterminated":
            write_ledger(path, None, records=3)
        else:
            write_ledger(path, None)
            with path.open("a", encoding="utf-8") as handle:
                handle.write('{"broken":')
        records, integrity = read_event_ledger(path, expected_run_id=RUN_ID)
        assert integrity["valid"] is False, kind
        assert integrity["integrity_status"] == expected_status
        assert records == []


def test_d1_terminal_event_must_agree_with_run_metadata(tmp_path: Path):
    execution = write_bid_ask_csv(tmp_path / "XAUUSD_15m.csv")
    run_dir = write_run_directory(
        tmp_path, execution=execution, metadata_status="ABORTED"
    )

    report = ANALYZER.analyze_saved_run(run_dir)

    integrity = report["event_ledger_integrity"]
    assert integrity["valid"] is False
    assert integrity["integrity_status"] == "RUN_STATUS_MISMATCH"
    assert integrity["run_status_metadata"] == "ABORTED"
    assert integrity["run_status_matches_ledger"] is False
    assert any("does not match run metadata" in error for error in integrity["errors"])


def test_d1_matching_run_metadata_keeps_the_ledger_valid(tmp_path: Path):
    execution = write_bid_ask_csv(tmp_path / "XAUUSD_15m.csv")
    run_dir = write_run_directory(
        tmp_path, execution=execution, metadata_status="ABORTED", ledger="aborted"
    )

    report = ANALYZER.analyze_saved_run(run_dir)

    integrity = report["event_ledger_integrity"]
    assert integrity["valid"] is True
    assert integrity["integrity_status"] == "VALID_ABORTED"
    assert integrity["run_status_matches_ledger"] is True
    assert integrity["run_status_metadata"] == "ABORTED"


# --------------------------------------------------------------------------- #
# D2 - CLI must fail on an incomplete ledger
# --------------------------------------------------------------------------- #


def test_d2_exit_codes_are_distinct_and_documented():
    codes = {
        EXIT_OK,
        EXIT_INVALID_INPUT,
        EXIT_LEDGER_INTEGRITY,
        EXIT_SOURCE_VERIFICATION,
        EXIT_ANALYSIS_FAILURE,
    }
    assert codes == {0, 2, 3, 4, 5}
    import xauusd_bot.systems.analysis_cli as cli

    documented = cli.__doc__ or ""
    for code in codes:
        assert f" {code} " in documented or f"\n{code}" in documented


def test_d2_cli_returns_zero_for_a_valid_completed_run(tmp_path: Path):
    execution = write_bid_ask_csv(tmp_path / "XAUUSD_15m.csv")
    run_dir = write_run_directory(tmp_path, execution=execution)

    assert analysis_main([str(run_dir)]) == EXIT_OK


def test_d2_cli_returns_zero_for_a_valid_aborted_run(tmp_path: Path):
    execution = write_bid_ask_csv(tmp_path / "XAUUSD_15m.csv")
    run_dir = write_run_directory(tmp_path, ledger="aborted", execution=execution)

    assert analysis_main([str(run_dir)]) == EXIT_OK


@pytest.mark.parametrize("ledger", ["empty", "unterminated", "truncated"])
def test_d2_cli_returns_ledger_integrity_for_unusable_ledgers(
    tmp_path: Path, ledger: str
):
    execution = write_bid_ask_csv(tmp_path / "XAUUSD_15m.csv")
    run_dir = write_run_directory(tmp_path, ledger=ledger, execution=execution)

    assert analysis_main([str(run_dir)]) == EXIT_LEDGER_INTEGRITY


def test_d2_cli_fails_when_the_ledger_is_missing(tmp_path: Path):
    execution = write_bid_ask_csv(tmp_path / "XAUUSD_15m.csv")
    run_dir = write_run_directory(tmp_path, ledger="missing", execution=execution)

    assert analysis_main([str(run_dir)]) == EXIT_LEDGER_INTEGRITY


def test_d2_cli_written_report_from_an_invalid_ledger_is_not_success(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
):
    execution = write_bid_ask_csv(tmp_path / "XAUUSD_15m.csv")
    run_dir = write_run_directory(tmp_path, ledger="unterminated", execution=execution)
    output = tmp_path / "report.json"

    code = analysis_main([str(run_dir), "--output", str(output)])

    assert code == EXIT_LEDGER_INTEGRITY
    document = json.loads(output.read_text(encoding="utf-8"))
    assert document["event_ledger_integrity"]["valid"] is False
    assert "not valid" in capsys.readouterr().err


def test_d2_cli_keeps_the_exclusive_output_creation(tmp_path: Path):
    execution = write_bid_ask_csv(tmp_path / "XAUUSD_15m.csv")
    run_dir = write_run_directory(tmp_path, execution=execution)
    output = tmp_path / "report.json"
    output.write_text("{}", encoding="utf-8")

    assert analysis_main([str(run_dir), "--output", str(output)]) == EXIT_INVALID_INPUT
    assert output.read_text(encoding="utf-8") == "{}"


def test_d2_cli_returns_invalid_input_for_a_missing_run_directory(tmp_path: Path):
    assert analysis_main([str(tmp_path / "does-not-exist")]) == EXIT_INVALID_INPUT


def test_d2_cli_returns_invalid_input_for_an_unknown_timezone(tmp_path: Path):
    execution = write_bid_ask_csv(tmp_path / "XAUUSD_15m.csv")
    run_dir = write_run_directory(tmp_path, execution=execution)

    assert analysis_main([str(run_dir), "--timezone", "Nowhere/Nope"]) == EXIT_INVALID_INPUT


# --------------------------------------------------------------------------- #
# D3 - CLI must fail when source verification fails
# --------------------------------------------------------------------------- #


def test_d3_cli_accepts_a_correct_explicit_hash(tmp_path: Path):
    execution = write_bid_ask_csv(tmp_path / "XAUUSD_15m.csv")
    run_dir = write_run_directory(tmp_path, execution=execution)

    code = analysis_main([str(run_dir), "--expected-execution-sha256", sha256(execution)])

    assert code == EXIT_OK


def test_d3_cli_rejects_an_incorrect_explicit_hash(tmp_path: Path):
    execution = write_bid_ask_csv(tmp_path / "XAUUSD_15m.csv")
    run_dir = write_run_directory(tmp_path, execution=execution)
    output = tmp_path / "report.json"

    code = analysis_main(
        [str(run_dir), "--expected-execution-sha256", "0" * 64, "--output", str(output)]
    )

    assert code == EXIT_SOURCE_VERIFICATION
    document = json.loads(output.read_text(encoding="utf-8"))
    assert document["excursion_analysis"]["status"] == "SOURCE_HASH_MISMATCH"
    assert document["excursion_analysis"]["verification_outcome"] == "FAILED"
    assert document["excursion_analysis"]["overall"]["trades_with_measurement"] == 0


def test_d3_cli_rejects_a_recorded_provenance_mismatch(tmp_path: Path):
    execution = write_bid_ask_csv(tmp_path / "XAUUSD_15m.csv")
    run_dir = write_run_directory(tmp_path, execution=execution)
    report = json.loads((run_dir / "report.json").read_text(encoding="utf-8"))
    report["data_sources"]["execution"]["sha256"] = "a" * 64
    (run_dir / "report.json").write_text(json.dumps(report), encoding="utf-8")

    assert analysis_main([str(run_dir)]) == EXIT_SOURCE_VERIFICATION


def test_d3_cli_rejects_a_missing_recorded_execution_dataset(tmp_path: Path):
    execution = write_bid_ask_csv(tmp_path / "XAUUSD_15m.csv")
    run_dir = write_run_directory(tmp_path, execution=execution)
    execution.unlink()

    code = analysis_main([str(run_dir)])

    assert code == EXIT_SOURCE_VERIFICATION


def test_d3_cli_reports_failed_verification_when_the_source_changed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    run_dir = write_run_directory(tmp_path)

    def fake(self, *args, **kwargs):
        return {
            "event_ledger_integrity": {
                "valid": True,
                "integrity_status": "VALID_COMPLETED",
                "errors": [],
            },
            "excursion_analysis": {
                "status": "SOURCE_CHANGED_DURING_ANALYSIS",
                "verification_outcome": "FAILED",
                "source_hash_match_status": "SOURCE_CHANGED_DURING_ANALYSIS",
            },
        }

    monkeypatch.setattr(
        AdvancedTradeAnalysisSystem, "analyze_saved_run", fake, raising=True
    )

    assert analysis_main([str(run_dir)]) == EXIT_SOURCE_VERIFICATION


def test_d3_missing_provenance_hash_is_not_a_verification_failure(tmp_path: Path):
    execution = write_bid_ask_csv(tmp_path / "XAUUSD_15m.csv")
    run_dir = write_run_directory(tmp_path, execution=execution, record_source=False)

    code = analysis_main([str(run_dir)])

    assert code == EXIT_OK


def test_d3_no_eligible_candle_is_a_valid_analysis(tmp_path: Path):
    execution = write_bid_ask_csv(tmp_path / "XAUUSD_15m.csv")
    short = make_trade(
        entry_time=datetime(2025, 1, 1, 10, 7), exit_time=datetime(2025, 1, 1, 10, 14)
    )
    run_dir = write_run_directory(tmp_path, execution=execution, trades=[short])
    output = tmp_path / "report.json"

    code = analysis_main([str(run_dir), "--output", str(output)])

    assert code == EXIT_OK
    document = json.loads(output.read_text(encoding="utf-8"))
    row = document["excursion_analysis"]["per_trade"][0]
    assert row["mae_price"] is None
    assert row["mfe_price"] is None
    assert row["excursion_status"] == "NO_COMPLETE_M15_CANDLES"
    assert document["excursion_analysis"]["verification_outcome"] == "VERIFIED"


def test_cli_unexpected_failure_exits_with_analysis_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    run_dir = write_run_directory(tmp_path)

    def explode(self, *args, **kwargs):
        raise RuntimeError("synthetic analysis explosion")

    monkeypatch.setattr(
        AdvancedTradeAnalysisSystem, "analyze_saved_run", explode, raising=True
    )

    assert analysis_main([str(run_dir)]) == EXIT_ANALYSIS_FAILURE


# --------------------------------------------------------------------------- #
# D4 - Financial statistics
# --------------------------------------------------------------------------- #


def trade_summary(trades: list[ClosedTrade]) -> dict[str, object]:
    return ANALYZER.analyze(trades, [])["trade_summary"]


def test_d4_gross_profit_and_loss_use_winning_and_losing_trades_only():
    trades = [
        make_trade(order_id="w1", net_pnl=10.0, costs=1.0),
        make_trade(order_id="l1", net_pnl=-4.0, costs=1.0),
        make_trade(order_id="w2", net_pnl=6.0, costs=0.0),
        make_trade(order_id="b1", net_pnl=0.0, costs=0.0),
    ]

    summary = trade_summary(trades)

    assert summary["trades"] == 4
    assert summary["wins"] == 2
    assert summary["losses"] == 1
    assert summary["breakeven"] == 1
    assert summary["gross_profit"] == pytest.approx(16.0)
    assert summary["gross_loss"] == pytest.approx(4.0)
    assert summary["profit_factor"] == pytest.approx(4.0)
    assert summary["profit_factor_defined"] is True
    assert summary["net_pnl"] == pytest.approx(12.0)
    assert summary["average_net_pnl"] == pytest.approx(3.0)
    # Before-cost total is reported separately and is not the winning total:
    # (10+1) + (-4+1) + 6 + 0 = 14, whereas gross_profit is 16.
    assert summary["gross_pnl"] == pytest.approx(14.0)
    assert summary["costs"] == pytest.approx(2.0)


def test_d4_gross_figures_are_consistent_with_the_profit_factor():
    trades = [
        make_trade(order_id="a", net_pnl=3.5),
        make_trade(order_id="b", net_pnl=-7.25),
        make_trade(order_id="c", net_pnl=1.75),
    ]

    summary = trade_summary(trades)

    assert summary["profit_factor"] == pytest.approx(
        summary["gross_profit"] / summary["gross_loss"]
    )
    assert summary["gross_loss"] == pytest.approx(7.25)


def test_d4_all_wins_has_an_undefined_profit_factor():
    summary = trade_summary([make_trade(order_id="a", net_pnl=5.0), make_trade(order_id="b", net_pnl=2.0)])

    assert summary["gross_profit"] == pytest.approx(7.0)
    assert summary["gross_loss"] == pytest.approx(0.0)
    assert summary["profit_factor"] is None
    assert summary["profit_factor_defined"] is False


def test_d4_all_losses_has_a_zero_profit_factor():
    summary = trade_summary([make_trade(order_id="a", net_pnl=-5.0), make_trade(order_id="b", net_pnl=-1.0)])

    assert summary["gross_profit"] == pytest.approx(0.0)
    assert summary["gross_loss"] == pytest.approx(6.0)
    assert summary["profit_factor"] == pytest.approx(0.0)
    assert summary["profit_factor_defined"] is True


def test_d4_all_breakeven_trades_are_neither_wins_nor_losses():
    summary = trade_summary([make_trade(order_id="a", net_pnl=0.0), make_trade(order_id="b", net_pnl=0.0)])

    assert summary["wins"] == 0
    assert summary["losses"] == 0
    assert summary["breakeven"] == 2
    assert summary["gross_profit"] == pytest.approx(0.0)
    assert summary["gross_loss"] == pytest.approx(0.0)
    assert summary["profit_factor"] is None
    assert summary["win_rate"] == pytest.approx(0.0)


def test_d4_empty_trade_list_is_explicitly_undefined():
    summary = trade_summary([])

    assert summary == {
        "trades": 0,
        "wins": 0,
        "losses": 0,
        "breakeven": 0,
        "win_rate": None,
        "net_pnl": 0.0,
        "gross_profit": 0.0,
        "gross_loss": 0.0,
        "gross_pnl": 0.0,
        "costs": 0.0,
        "profit_factor": None,
        "profit_factor_defined": False,
        "average_net_pnl": None,
    }


def test_d4_non_finite_values_abort_instead_of_emitting_invalid_json():
    bad = make_trade(net_pnl=float("nan"))

    with pytest.raises(AdvancedAnalysisError):
        ANALYZER.analyze([bad], [])


def test_d4_report_emits_no_nan_or_infinity():
    summary = trade_summary(
        [make_trade(order_id="a", net_pnl=1.5), make_trade(order_id="b", net_pnl=-1.0)]
    )

    json.dumps(summary, allow_nan=False)


def test_d4_line_and_breakdown_stats_share_the_same_basis():
    trades = [
        make_trade(order_id="a", net_pnl=4.0, monthly="M1", weekly="W1"),
        make_trade(order_id="b", net_pnl=-2.0, monthly="M1", weekly="W1"),
    ]

    report = ANALYZER.analyze(trades, [])

    monthly = report["trade_breakdown"]["by_monthly_line"]["M1"]
    assert monthly["gross_profit"] == pytest.approx(4.0)
    assert monthly["gross_loss"] == pytest.approx(2.0)
    assert monthly["profit_factor"] == pytest.approx(2.0)
    assert report["line_analysis"]["monthly"]["M1"]["closed_trade_performance"] == monthly


# --------------------------------------------------------------------------- #
# D5 - Rejection causes versus rule-validity codes
# --------------------------------------------------------------------------- #


def write_rejection_ledger(path: Path) -> Path:
    writer = EventLedgerWriter(path, run_id=RUN_ID, instrument="XAUUSD")
    writer.emit("RUN_STARTED", source_system="runner")
    writer.emit(
        "STRATEGY_DECISION_CREATED",
        source_system="trading",
        decision_id="d1",
        payload={
            "candidate_count": 5,
            "blocked_reasons": ["CONFLUENCE_TOLERANCE_UNDEFINED"],
            "missing_settings": ["confluence_tolerance_pips"],
        },
    )
    candidates = [
        ("c1", "CONFLUENCE", True, "VALID_CONFLUENCE", []),
        ("c2", "STANDALONE_MONTHLY", True, "VALID_STANDALONE_MONTHLY", []),
        ("c3", "STANDALONE_WEEKLY", False, "REJECTED_STANDALONE_WEEKLY", ["NOT_SELECTED_NEAREST"]),
        (
            "c4",
            "CONFLUENCE",
            False,
            "VALID_CONFLUENCE",
            ["MONTHLY_ALREADY_USED", "WEEKLY_ALREADY_USED"],
        ),
        ("c5", "STANDALONE_MONTHLY", False, "VALID_STANDALONE_MONTHLY", []),
    ]
    for candidate_id, kind, eligible, rule, blockers in candidates:
        writer.emit(
            "CANDIDATE_EVALUATED",
            source_system="trading",
            candidate_id=candidate_id,
            decision_id="d1",
            payload={
                "candidate": {"kind": kind, "monthly": "M1", "weekly": "W1"},
                "eligible": eligible,
                "rule_reason": rule,
                "blockers": blockers,
            },
        )
    writer.emit(
        "ORDER_INTENT_CREATED", source_system="trading", candidate_id="c1", order_id="o1"
    )
    writer.emit(
        "ORDER_INTENT_NOT_PLACED",
        source_system="trading",
        candidate_id="c1",
        order_id="o1",
        payload={"reason": "PENDING_ORDER_LIMIT_REACHED"},
    )
    writer.emit(
        "ORDER_REJECTED",
        source_system="execution",
        candidate_id="c1",
        order_id="o2",
        payload={"reason": "ORDER_SIDE_BLOCKED"},
    )
    writer.finish("COMPLETED")
    return path


def rejection_report(tmp_path: Path) -> dict[str, object]:
    path = write_rejection_ledger(tmp_path / "events.jsonl")
    records, integrity = read_event_ledger(path, expected_run_id=RUN_ID)
    assert integrity["valid"] is True
    return ANALYZER.analyze([], records, run_id=RUN_ID, event_ledger_integrity=integrity)


def test_d5_rule_validity_codes_are_never_rejection_causes(tmp_path: Path):
    analysis = rejection_report(tmp_path)["rejection_analysis"]

    assert analysis["rule_validity_counts"] == {
        "VALID_CONFLUENCE": 2,
        "VALID_STANDALONE_MONTHLY": 2,
    }
    assert analysis["rule_rejection_counts"] == {"REJECTED_STANDALONE_WEEKLY": 1}
    blockers = analysis["blocker_counts"]
    assert set(blockers) == {"NOT_SELECTED_NEAREST", "MONTHLY_ALREADY_USED", "WEEKLY_ALREADY_USED"}
    assert not any(code.startswith("VALID_") for code in blockers)
    assert not any(
        code.startswith("VALID_")
        for code in analysis["rejections"]["cause_counts"]
    )
    assert "rule_reason_counts" not in analysis
    assert "all_rule_reason_counts" not in analysis


def test_d5_multiple_blockers_are_counted_per_candidate_and_per_occurrence(tmp_path: Path):
    analysis = rejection_report(tmp_path)["rejection_analysis"]
    rejections = analysis["rejections"]

    assert rejections["rejected_candidates"] == 3
    assert rejections["classified_candidates"] == 2
    # c3 has a blocker and a rejecting rule code; c4 has two blockers.
    assert rejections["cause_counts"] == {
        "NOT_SELECTED_NEAREST": 1,
        "REJECTED_STANDALONE_WEEKLY": 1,
        "MONTHLY_ALREADY_USED": 1,
        "WEEKLY_ALREADY_USED": 1,
    }
    # Causes per candidate, so the total may exceed the classified count.
    assert rejections["cause_occurrence_total"] == 4
    assert rejections["cause_occurrence_total"] > rejections["classified_candidates"]


def test_d5_rejections_without_a_reason_are_exposed_not_dropped(tmp_path: Path):
    analysis = rejection_report(tmp_path)["rejection_analysis"]

    # c5 was rejected with a VALID_* code and no blocker: a validity code must
    # never be reused as its rejection reason, so it stays unclassified.
    assert analysis["rejections"]["unclassified_candidates"] == 1
    assert analysis["rejections"]["classified_candidates"] == 2
    assert (
        analysis["rejections"]["classified_candidates"]
        + analysis["rejections"]["unclassified_candidates"]
        == analysis["rejections"]["rejected_candidates"]
    )


def test_d5_decision_level_and_order_level_reasons_stay_separate(tmp_path: Path):
    analysis = rejection_report(tmp_path)["rejection_analysis"]

    assert analysis["decision_blocked_reason_counts"] == {
        "CONFLUENCE_TOLERANCE_UNDEFINED": 1
    }
    assert analysis["missing_setting_counts"] == {"confluence_tolerance_pips": 1}
    assert analysis["order_intent_not_placed_reason_counts"] == {
        "PENDING_ORDER_LIMIT_REACHED": 1
    }
    assert analysis["order_rejection_reason_counts"] == {"ORDER_SIDE_BLOCKED": 1}
    assert analysis["decision_candidate_reconciliation"]["matches"] is True


def test_d5_rule_level_rejections_count_as_causes(tmp_path: Path):
    """A non-VALID_* rule code is the rule's own rejection reason."""
    analysis = rejection_report(tmp_path)["rejection_analysis"]

    assert analysis["rejections"]["cause_counts"]["REJECTED_STANDALONE_WEEKLY"] == 1
    assert analysis["rule_rejection_counts"]["REJECTED_STANDALONE_WEEKLY"] == 1
    assert "REJECTED_STANDALONE_WEEKLY" not in analysis["rule_validity_counts"]


def test_d5_rule_validity_is_split_by_eligibility(tmp_path: Path):
    analysis = rejection_report(tmp_path)["rejection_analysis"]

    assert analysis["rule_validity_by_eligibility"]["VALID_CONFLUENCE"] == {
        "eligible": 1,
        "rejected": 1,
    }
    assert analysis["rule_validity_by_eligibility"]["VALID_STANDALONE_MONTHLY"] == {
        "eligible": 1,
        "rejected": 1,
    }


# --------------------------------------------------------------------------- #
# D7 - Legacy CONFLUENCE attribution
# --------------------------------------------------------------------------- #

MONTHLY_LINE = "XAUUSD:MONTHLY:2025-01:L0"
WEEKLY_LINE = "XAUUSD:WEEKLY:2025-W01:L1"
UNKNOWN_LINE = "XAUUSD:MONTHLY:2099-01:L9"
SHARED_LINE = "XAUUSD:SHARED:L0"


def write_attribution_ledger(path: Path) -> Path:
    writer = EventLedgerWriter(path, run_id=RUN_ID, instrument="XAUUSD")
    writer.emit("RUN_STARTED", source_system="runner")
    writer.emit(
        "NUMERIC_LINE_SNAPSHOT_PUBLISHED",
        source_system="data",
        payload={
            "lines": [
                {"line_id": MONTHLY_LINE, "timeframe": "MONTHLY"},
                {"line_id": WEEKLY_LINE, "timeframe": "WEEKLY"},
                {"line_id": SHARED_LINE, "timeframe": "MONTHLY"},
            ]
        },
    )
    writer.emit(
        "NUMERIC_LINE_SNAPSHOT_PUBLISHED",
        source_system="data",
        payload={"lines": [{"line_id": SHARED_LINE, "timeframe": "WEEKLY"}]},
    )
    # Legacy confluence candidate: only event-level line_ids.
    writer.emit(
        "CANDIDATE_EVALUATED",
        source_system="trading",
        candidate_id="legacy-confluence",
        line_ids=[MONTHLY_LINE, WEEKLY_LINE],
        payload={
            "candidate": {"kind": "CONFLUENCE"},
            "eligible": True,
            "rule_reason": "VALID_CONFLUENCE",
        },
    )
    # Legacy confluence candidate whose line was never published.
    writer.emit(
        "CANDIDATE_EVALUATED",
        source_system="trading",
        candidate_id="legacy-unknown",
        line_ids=[UNKNOWN_LINE],
        payload={
            "candidate": {"kind": "CONFLUENCE"},
            "eligible": False,
            "rule_reason": "VALID_CONFLUENCE",
            "blockers": ["LINE_AT_MARKET_PRICE"],
        },
    )
    # Legacy candidate whose line is published under two timeframes.
    writer.emit(
        "CANDIDATE_EVALUATED",
        source_system="trading",
        candidate_id="legacy-ambiguous",
        line_ids=[SHARED_LINE],
        payload={
            "candidate": {"kind": "CONFLUENCE"},
            "eligible": True,
            "rule_reason": "VALID_CONFLUENCE",
        },
    )
    # Legacy single-line standalone candidate: the kind states the timeframe.
    writer.emit(
        "CANDIDATE_EVALUATED",
        source_system="trading",
        candidate_id="legacy-standalone",
        line_ids=["XAUUSD:WEEKLY:2025-W02:L3"],
        payload={
            "candidate": {"kind": "STANDALONE_WEEKLY"},
            "eligible": True,
            "rule_reason": "REJECTED_STANDALONE_WEEKLY",
        },
    )
    # Modern candidate carries explicit fields.
    writer.emit(
        "CANDIDATE_EVALUATED",
        source_system="trading",
        candidate_id="modern",
        line_ids=[MONTHLY_LINE, WEEKLY_LINE],
        payload={
            "candidate": {
                "kind": "CONFLUENCE",
                "monthly": MONTHLY_LINE,
                "weekly": WEEKLY_LINE,
            },
            "eligible": True,
            "rule_reason": "VALID_CONFLUENCE",
        },
    )
    writer.finish("COMPLETED")
    return path


def attribution_report(tmp_path: Path) -> dict[str, object]:
    path = write_attribution_ledger(tmp_path / "events.jsonl")
    records, integrity = read_event_ledger(path, expected_run_id=RUN_ID)
    assert integrity["valid"] is True
    return ANALYZER.analyze([], records, run_id=RUN_ID, event_ledger_integrity=integrity)


def test_d7_legacy_confluence_is_attributed_from_published_snapshots(tmp_path: Path):
    analysis = attribution_report(tmp_path)["line_analysis"]

    # legacy-confluence + modern both reference the same Monthly/Weekly lines.
    assert analysis["monthly"][MONTHLY_LINE]["candidate_count"] == 2
    assert analysis["weekly"][WEEKLY_LINE]["candidate_count"] == 2
    assert analysis["attribution"]["counts"]["legacy_line_ids"] == 1
    assert analysis["attribution"]["counts"]["modern_candidate_fields"] == 1


def test_d7_attribution_never_cross_assigns_timeframes(tmp_path: Path):
    analysis = attribution_report(tmp_path)["line_analysis"]

    assert WEEKLY_LINE not in analysis["monthly"]
    assert MONTHLY_LINE not in analysis["weekly"]
    assert SHARED_LINE not in analysis["monthly"]
    assert SHARED_LINE not in analysis["weekly"]
    assert UNKNOWN_LINE not in analysis["monthly"]


def test_d7_unattributable_legacy_candidates_are_reported(tmp_path: Path):
    analysis = attribution_report(tmp_path)["line_analysis"]
    attribution = analysis["attribution"]

    assert attribution["unattributed_candidates"] == 2
    by_id = {entry["candidate_id"]: entry for entry in attribution["unattributed"]}
    assert set(by_id) == {"legacy-unknown", "legacy-ambiguous"}
    assert by_id["legacy-unknown"]["unresolved_line_ids"] == [UNKNOWN_LINE]
    assert by_id["legacy-ambiguous"]["unresolved_line_ids"] == [SHARED_LINE]
    assert "published line snapshot" in by_id["legacy-unknown"]["reason"]


def test_d7_single_line_standalone_kind_is_used_as_evidence(tmp_path: Path):
    analysis = attribution_report(tmp_path)["line_analysis"]

    assert analysis["attribution"]["counts"]["kind_fallback"] == 1
    assert analysis["weekly"]["XAUUSD:WEEKLY:2025-W02:L3"]["candidate_count"] == 1


def test_d7_no_candidate_is_counted_twice_in_one_timeframe(tmp_path: Path):
    analysis = attribution_report(tmp_path)["line_analysis"]

    monthly_total = sum(row["candidate_count"] for row in analysis["monthly"].values())
    weekly_total = sum(row["candidate_count"] for row in analysis["weekly"].values())
    # 4 attributable candidates: legacy-confluence, legacy-standalone, modern,
    # and neither ambiguous nor unknown.
    assert monthly_total == 2
    assert weekly_total == 3


# --------------------------------------------------------------------------- #
# D9 - Missing Bid/Ask source behaviour
# --------------------------------------------------------------------------- #


def excursion_report(tmp_path: Path, path: Path) -> dict[str, object]:
    return ANALYZER.analyze(
        [make_trade()],
        [],
        execution_data_path=path,
        expected_execution_sha256=sha256(path),
    )


def test_d9_valid_bid_ask_source_is_measured(tmp_path: Path):
    path = write_bid_ask_csv(tmp_path / "XAUUSD_15m.csv")

    analysis = excursion_report(tmp_path, path)["excursion_analysis"]

    assert analysis["status"] == "COMPLETED"
    assert analysis["verification_outcome"] == "VERIFIED"
    assert analysis["per_trade"][0]["complete_m15_bars"] == 2
    assert analysis["per_trade"][0]["mae_price"] is not None


def test_d9_single_price_source_is_unavailable_not_approximated(tmp_path: Path):
    path = tmp_path / "LEGACY.csv"
    path.write_text(
        SINGLE_PRICE_HEADER
        + "\n2025-01-01 10:15:00,100,107,93,102\n2025-01-01 10:30:00,102,110,90,101\n",
        encoding="utf-8",
    )

    analysis = excursion_report(tmp_path, path)["excursion_analysis"]

    assert analysis["status"] == "SOURCE_LACKS_BID_ASK"
    assert analysis["reason_code"] == "SOURCE_LACKS_BID_ASK"
    assert analysis["verification_outcome"] == "SOURCE_UNSUPPORTED"
    assert analysis["missing_price_sides"] == ["BID", "ASK"]
    assert analysis["per_trade"][0]["mae_price"] is None
    assert analysis["per_trade"][0]["mfe_price"] is None
    assert analysis["per_trade"][0]["complete_m15_bars"] == 0
    assert analysis["per_trade"][0]["excursion_status"] == "SOURCE_LACKS_BID_ASK"


def test_d9_missing_ask_side_names_the_missing_side(tmp_path: Path):
    path = tmp_path / "BID_ONLY.csv"
    path.write_text(
        "timestamp,bid_open,bid_high,bid_low,bid_close\n"
        "2025-01-01 10:15:00+00:00,100,107,93,102\n",
        encoding="utf-8",
    )

    analysis = excursion_report(tmp_path, path)["excursion_analysis"]

    assert analysis["status"] == "SOURCE_LACKS_BID_ASK"
    assert analysis["missing_price_sides"] == ["ASK"]
    assert "ask_high" in analysis["missing_price_columns"]
    assert analysis["overall"]["trades_with_measurement"] == 0


def test_d9_missing_bid_side_names_the_missing_side(tmp_path: Path):
    path = tmp_path / "ASK_ONLY.csv"
    path.write_text(
        "timestamp,ask_open,ask_high,ask_low,ask_close\n"
        "2025-01-01 10:15:00+00:00,100,107,93,102\n",
        encoding="utf-8",
    )

    analysis = excursion_report(tmp_path, path)["excursion_analysis"]

    assert analysis["status"] == "SOURCE_LACKS_BID_ASK"
    assert analysis["missing_price_sides"] == ["BID"]
    assert "bid_high" in analysis["missing_price_columns"]


def test_d9_malformed_execution_csv_is_an_analysis_error(tmp_path: Path):
    path = tmp_path / "BROKEN.csv"
    path.write_text(
        BID_ASK_HEADER + "\n2025-01-01 10:15:00+00:00,100,not-a-number,93,102,1,"
        "100.2,107.2,93.2,102.2,1,0.2\n",
        encoding="utf-8",
    )

    analysis = excursion_report(tmp_path, path)["excursion_analysis"]

    assert analysis["status"] == "ANALYSIS_ERROR"
    assert analysis["verification_outcome"] == "ERROR"


def test_d9_missing_execution_dataset_is_reported_separately(tmp_path: Path):
    report = ANALYZER.analyze(
        [make_trade()],
        [],
        execution_data_path=tmp_path / "absent.csv",
        expected_execution_sha256="0" * 64,
    )

    analysis = report["excursion_analysis"]
    assert analysis["status"] == "UNAVAILABLE"
    assert analysis["reason_code"] == "EXECUTION_DATA_MISSING"
    assert analysis["verification_outcome"] == "FAILED"
    assert report["excursion_analysis"]["per_trade"][0]["mae_price"] is None


def test_d9_hash_mismatch_is_never_measured(tmp_path: Path):
    path = write_bid_ask_csv(tmp_path / "XAUUSD_15m.csv")

    report = ANALYZER.analyze(
        [make_trade()], [], execution_data_path=path, expected_execution_sha256="0" * 64
    )

    analysis = report["excursion_analysis"]
    assert analysis["status"] == "SOURCE_HASH_MISMATCH"
    assert analysis["verification_outcome"] == "FAILED"
    assert analysis["source_hash_verified"] is False
    assert analysis["overall"]["trades_with_measurement"] == 0


def test_d9_analysis_failure_does_not_lose_the_trade_report(tmp_path: Path):
    path = tmp_path / "BROKEN.csv"
    path.write_text(BID_ASK_HEADER + "\nnot,a,valid,row\n", encoding="utf-8")

    report = ANALYZER.analyze(
        [make_trade()], [], execution_data_path=path, expected_execution_sha256=sha256(path)
    )

    assert report["trade_summary"]["trades"] == 1
    assert report["strategy_feedback_enabled"] is False
    assert report["excursion_analysis"]["status"] == "ANALYSIS_ERROR"


# --------------------------------------------------------------------------- #
# D6 - Analysis status model (pure classification; HTTP/runner coverage lives in
# test_webui_api.py and test_webui_runner.py)
# --------------------------------------------------------------------------- #


def analysis_document(**overrides) -> dict[str, object]:
    document: dict[str, object] = {
        "analysis_version": "advanced_trade_analysis_v1",
        "event_ledger_integrity": {
            "valid": True,
            "integrity_status": "VALID_COMPLETED",
            "errors": [],
        },
        "excursion_analysis": {"status": "COMPLETED", "verification_outcome": "VERIFIED"},
    }
    document.update(overrides)
    return document


def test_d6_valid_analysis_is_completed():
    from xauusd_bot.webui.runner import analysis_block

    block = analysis_block(analysis_document(), written=True, error=None)

    assert block["status"] == "COMPLETED"
    assert block["ledger_valid"] is True
    assert block["ledger_integrity_status"] == "VALID_COMPLETED"
    assert block["warnings"] == []
    assert block["filename"] == "trade_analysis.json"


def test_d6_invalid_ledger_is_never_completed():
    from xauusd_bot.webui.runner import analysis_block

    document = analysis_document(
        event_ledger_integrity={
            "valid": False,
            "integrity_status": "INCOMPLETE",
            "errors": ["Event Ledger has no terminal lifecycle event"],
        }
    )

    block = analysis_block(document, written=True, error=None)

    assert block["status"] == "INVALID"
    assert block["ledger_valid"] is False
    assert any("INCOMPLETE" in warning for warning in block["warnings"])


def test_d6_partial_or_unmeasurable_analysis_is_degraded():
    from xauusd_bot.webui.runner import analysis_block

    partial = analysis_block(analysis_document(), written=True, error=None, partial_run=True)
    unsupported = analysis_block(
        analysis_document(
            excursion_analysis={
                "status": "SOURCE_LACKS_BID_ASK",
                "verification_outcome": "SOURCE_UNSUPPORTED",
                "reason": "no Bid/Ask columns",
            }
        ),
        written=True,
        error=None,
    )

    assert partial["status"] == "DEGRADED"
    assert partial["partial_run"] is True
    assert unsupported["status"] == "DEGRADED"
    assert unsupported["warnings"]


def test_d6_generation_failure_and_unavailability_are_distinct():
    from xauusd_bot.webui.runner import analysis_block

    failed = analysis_block(None, written=False, error="RuntimeError: boom")
    unavailable = analysis_block(None, written=False, error=None)

    assert failed["status"] == "FAILED"
    assert failed["filename"] is None
    assert unavailable["status"] == "UNAVAILABLE"


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
def test_d6_frontend_suffix_logic_executes_correctly():
    """Run the shipped JS helper, so the mapping is exercised and not just grepped."""
    source = (
        Path(__file__).resolve().parents[1]
        / "src"
        / "xauusd_bot"
        / "webui"
        / "static"
        / "app.js"
    ).read_text(encoding="utf-8")

    def block(marker: str) -> str:
        start = source.index(marker)
        depth = 0
        for position in range(start, len(source)):
            char = source[position]
            if char == "{":
                depth += 1
            elif char == "}":
                depth -= 1
                if depth == 0:
                    return source[start : position + 1]
        raise AssertionError(f"unbalanced block for {marker}")

    script = "\n".join(
        [
            block("const ANALYSIS_STATUS_LABELS = {"),
            block("function analysisStatusSuffix(status) {"),
            "console.log(JSON.stringify({",
            "  keys: Object.keys(ANALYSIS_STATUS_LABELS).sort(),",
            "  completed: analysisStatusSuffix('COMPLETED'),",
            "  invalid: analysisStatusSuffix('INVALID'),",
            "  degraded: analysisStatusSuffix('DEGRADED'),",
            "  failed: analysisStatusSuffix('FAILED'),",
            "  none: analysisStatusSuffix(null),",
            "}));",
        ]
    )
    completed = subprocess.run(
        ["node", "-e", script], capture_output=True, text=True, timeout=60
    )
    assert completed.returncode == 0, completed.stderr
    payload = json.loads(completed.stdout)

    assert payload["keys"] == [
        "COMPLETED",
        "DEGRADED",
        "FAILED",
        "INVALID",
        "UNAVAILABLE",
    ]
    assert payload["completed"] == ""
    assert payload["invalid"] == " (invalid data)"
    assert payload["degraded"] == " (degraded)"
    assert payload["failed"] == " (failed)"
    assert payload["none"] == ""


def test_d6_frontend_renders_analysis_status_and_gates_the_download():
    source = (
        Path(__file__).resolve().parents[1]
        / "src"
        / "xauusd_bot"
        / "webui"
        / "static"
        / "app.js"
    ).read_text(encoding="utf-8")

    assert "analysisStatusBadge(analysisStatus)" in source
    assert "run.summary?.advanced_trade_analysis_status" in source
    assert "run.summary?.advanced_trade_analysis_warnings" in source
    # The download link exists only for a registered artifact and names the status.
    assert "run.artifacts?.trade_analysis" in source
    assert "Advanced Trade Analysis${analysisStatusSuffix(analysisStatus)}" in source
