from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path

import pytest

from xauusd_bot.broker import ClosedTrade
from xauusd_bot.systems.advanced_analysis import (
    AdvancedAnalysisError,
    AdvancedTradeAnalysisSystem,
    read_event_ledger,
)
from xauusd_bot.systems.event_ledger import EventLedgerWriter

HEADER = (
    "timestamp,bid_open,bid_high,bid_low,bid_close,bid_volume,"
    "ask_open,ask_high,ask_low,ask_close,ask_volume,spread_close"
)


def make_trade(*, side: str = "BUY", order_id: str = "order-1") -> ClosedTrade:
    return ClosedTrade(
        order_id=order_id,
        ticket=f"ticket-{order_id}",
        kind="CONFLUENCE",
        candidate_key="CONFLUENCE|M1|W1",
        side=side,
        lot_size=0.01,
        entry_price=100.2 if side == "BUY" else 100.0,
        stop_loss=95.2,
        take_profit=104.2,
        entry_time=datetime(2025, 1, 1, 10, 7),
        exit_time=datetime(2025, 1, 1, 10, 53),
        exit_price=104.2 if side == "BUY" else 96.0,
        exit_reason="TAKE_PROFIT" if side == "BUY" else "STOP_LOSS",
        gross_pnl=4.0 if side == "BUY" else -4.0,
        costs=0.0,
        net_pnl=4.0 if side == "BUY" else -4.0,
        reference_price=100.0,
        cycle_id="2025-01/2025-W01",
        monthly_level_id="M1",
        weekly_level_id="W1",
    )


def write_m15(path: Path) -> Path:
    rows = [
        # Entry and exit bars are deliberately volatile; both are partial and
        # must be excluded from excursion estimates.
        ("2025-01-01 10:00:00+00:00", 100, 120, 80, 100),
        ("2025-01-01 10:15:00+00:00", 100, 107, 93, 102),
        ("2025-01-01 10:30:00+00:00", 102, 110, 90, 101),
        ("2025-01-01 10:45:00+00:00", 101, 130, 70, 104),
    ]
    with path.open("w", encoding="utf-8", newline="") as handle:
        handle.write(HEADER + "\n")
        for stamp, opening, high, low, close in rows:
            spread = 0.2
            handle.write(
                f"{stamp},{opening},{high},{low},{close},1,"
                f"{opening + spread},{high + spread},{low + spread},{close + spread},1,{spread}\n"
            )
    return path


def write_sample_ledger(path: Path, run_id: str = "analysis-run") -> None:
    writer = EventLedgerWriter(path, run_id=run_id, instrument="XAUUSD")
    writer.emit("RUN_QUEUED", source_system="runner")
    writer.emit("RUN_STARTED", source_system="runner")
    writer.emit(
        "STRATEGY_DECISION_CREATED",
        occurred_at="2025-01-01T10:00:00Z",
        source_system="trading",
        decision_id="decision-1",
        candle_id="XAUUSD|M15|2025-01-01T10:00:00",
        line_snapshot_ids={"monthly": "ms-1", "weekly": "ws-1"},
        payload={"candidate_count": 2, "accepted_candidates": 1, "rejected_candidates": 1},
    )
    writer.emit(
        "CANDIDATE_EVALUATED",
        occurred_at="2025-01-01T10:00:00Z",
        source_system="trading",
        candidate_id="candidate-1",
        decision_id="decision-1",
        line_ids=["M1", "W1"],
        line_snapshot_ids={"monthly": "ms-1", "weekly": "ws-1"},
        payload={
            "candidate": {"key": "C1", "kind": "CONFLUENCE", "monthly": "M1", "weekly": "W1"},
            "eligible": True,
            "rule_reason": "VALID_CONFLUENCE",
            "blockers": [],
        },
    )
    writer.emit(
        "CANDIDATE_EVALUATED",
        occurred_at="2025-01-01T10:00:00Z",
        source_system="trading",
        candidate_id="candidate-2",
        decision_id="decision-1",
        line_ids=["M2"],
        line_snapshot_ids={"monthly": "ms-1", "weekly": "ws-1"},
        payload={
            "candidate": {"key": "C2", "kind": "STANDALONE_MONTHLY", "monthly": "M2", "weekly": None},
            "eligible": False,
            "rule_reason": "VALID_STANDALONE_MONTHLY",
            "blockers": ["MONTHLY_ALREADY_USED"],
        },
    )
    writer.emit(
        "ORDER_INTENT_CREATED", source_system="trading", candidate_id="candidate-1",
        decision_id="decision-1", order_id="order-1", line_ids=["M1", "W1"],
        line_snapshot_ids={"monthly": "ms-1", "weekly": "ws-1"}, payload={"side": "BUY"},
    )
    writer.emit(
        "ORDER_PLACED", source_system="execution", candidate_id="candidate-1",
        decision_id="decision-1", order_id="order-1", line_ids=["M1", "W1"],
        line_snapshot_ids={"monthly": "ms-1", "weekly": "ws-1"}, payload={"price": 100.5},
    )
    writer.emit(
        "ORDER_FILLED", source_system="execution", candidate_id="candidate-1",
        decision_id="decision-1", order_id="order-1", fill_id="fill-1",
        trade_id="order-1|ticket-order-1", line_ids=["M1", "W1"],
        line_snapshot_ids={"monthly": "ms-1", "weekly": "ws-1"}, payload={"price": 100.5},
    )
    trade = make_trade()
    writer.emit(
        "TRADE_CLOSED", occurred_at=trade.exit_time, source_system="execution",
        candidate_id="candidate-1", decision_id="decision-1", order_id="order-1",
        fill_id="fill-1", trade_id="order-1|ticket-order-1", candle_id="XAUUSD|M15|2025-01-01T10:45:00",
        line_ids=["M1", "W1"], line_snapshot_ids={"monthly": "ms-1", "weekly": "ws-1"},
        payload=trade.to_dict(),
    )
    writer.finish("COMPLETED", payload={"trades": 1})


def test_read_event_ledger_validates_append_only_sequence_and_run_identity(tmp_path: Path):
    path = tmp_path / "events.jsonl"
    write_sample_ledger(path)

    records, integrity = read_event_ledger(
        path, expected_run_id="analysis-run", expected_instrument="XAUUSD"
    )

    assert integrity["valid"] is True
    assert integrity["terminal_event"] == "RUN_COMPLETED"
    assert integrity["event_count"] == len(records)
    assert integrity["sha256"]
    assert [record["sequence"] for record in records] == list(range(1, len(records) + 1))


def test_read_event_ledger_rejects_truncated_or_mixed_sequence(tmp_path: Path):
    path = tmp_path / "events.jsonl"
    writer = EventLedgerWriter(path, run_id="analysis-run", instrument="XAUUSD")
    writer.emit("RUN_QUEUED", source_system="runner")
    writer.close()
    with path.open("a", encoding="utf-8") as handle:
        handle.write('{"broken":')
    records, integrity = read_event_ledger(path)
    assert records == []
    assert integrity["valid"] is False
    assert "incomplete final JSONL record" in integrity["errors"][0]


def test_advanced_analysis_builds_decision_funnel_rejections_and_trade_lineage(tmp_path: Path):
    ledger_path = tmp_path / "events.jsonl"
    write_sample_ledger(ledger_path)
    events, integrity = read_event_ledger(ledger_path, expected_run_id="analysis-run")
    analyzer = AdvancedTradeAnalysisSystem("Asia/Tehran")

    report = analyzer.analyze(
        [make_trade()], events, run_id="analysis-run", run_status="COMPLETED",
        event_ledger_integrity=integrity,
    )

    assert report["strategy_feedback_enabled"] is False
    assert report["decision_funnel"]["decisions"] == 1
    assert report["decision_funnel"]["candidates"] == {
        "total": 2,
        "eligible": 1,
        "rejected": 1,
        "eligible_rate": 0.5,
        "eligible_with_order_intent": 1,
        "eligible_without_order_intent": 0,
        "with_intent_not_placed": 0,
    }
    assert report["rejection_analysis"]["blocker_counts"] == {"MONTHLY_ALREADY_USED": 1}
    # Rule validity codes are reported separately from rejection causes.
    assert "rule_reason_counts" not in report["rejection_analysis"]
    assert report["rejection_analysis"]["rule_validity_counts"] == {
        "VALID_CONFLUENCE": 1,
        "VALID_STANDALONE_MONTHLY": 1,
    }
    assert report["rejection_analysis"]["rule_validity_by_eligibility"][
        "VALID_STANDALONE_MONTHLY"
    ] == {"rejected": 1}
    assert report["rejection_analysis"]["rejections"]["rejected_candidates"] == 1
    assert report["rejection_analysis"]["rejections"]["unclassified_candidates"] == 0
    assert report["rejection_analysis"]["decision_candidate_reconciliation"]["matches"] is True
    assert report["trade_breakdown"]["by_exit_hour"]["14"]["trades"] == 1
    assert report["trade_breakdown"]["by_exit_weekday"]["Wednesday"]["trades"] == 1
    assert report["decision_funnel"]["orders"]["filled"] == 1
    assert report["trade_lineage"]["fully_traceable"] == 1
    assert report["trade_lineage"]["coverage_rate"] == 1.0
    # Monthly and Weekly candidate counts must not be cross-attributed.
    assert report["line_analysis"]["monthly"]["M1"]["candidate_count"] == 1
    assert report["line_analysis"]["monthly"]["M2"]["candidate_count"] == 1
    assert "W1" not in report["line_analysis"]["monthly"]
    assert report["line_analysis"]["weekly"]["W1"]["candidate_count"] == 1
    assert "M1" not in report["line_analysis"]["weekly"]


def test_m15_excursions_use_bid_for_buy_ask_for_sell_and_exclude_partial_bars(tmp_path: Path):
    path = write_m15(tmp_path / "XAUUSD_15m.csv")
    trades = [make_trade(side="BUY", order_id="buy-order"), make_trade(side="SELL", order_id="sell-order")]
    analyzer = AdvancedTradeAnalysisSystem()

    report = analyzer.analyze(
        trades, [], execution_data_path=path, expected_execution_sha256=__import__("hashlib").sha256(path.read_bytes()).hexdigest()
    )
    by_order = {item["order_id"]: item for item in report["excursion_analysis"]["per_trade"]}

    buy = by_order["buy-order"]
    sell = by_order["sell-order"]
    assert buy["complete_m15_bars"] == 2
    assert buy["mfe_price"] == pytest.approx(9.8)
    assert buy["mae_price"] == pytest.approx(10.2)
    assert sell["complete_m15_bars"] == 2
    assert sell["mfe_price"] == pytest.approx(9.8)
    assert sell["mae_price"] == pytest.approx(10.2)
    assert report["excursion_analysis"]["partial_entry_and_exit_candles_excluded"] is True
    assert report["excursion_analysis"]["source_hash_verified"] is True
    assert report["excursion_analysis"]["source_hash_match_status"] == "MATCH"
    assert report["excursion_analysis"]["source_unchanged_during_analysis"] is True


def test_m15_excursions_exclude_entry_bar_even_when_entry_time_equals_bar_open(tmp_path: Path):
    path = write_m15(tmp_path / "XAUUSD_15m.csv")
    trade = make_trade()
    trade = ClosedTrade(
        **{**trade.__dict__, "entry_time": datetime(2025, 1, 1, 10, 0),
           "exit_time": datetime(2025, 1, 1, 10, 53)}
    )
    expected_hash = __import__("hashlib").sha256(path.read_bytes()).hexdigest()
    report = AdvancedTradeAnalysisSystem().analyze(
        [trade], [], execution_data_path=path, expected_execution_sha256=expected_hash
    )
    row = report["excursion_analysis"]["per_trade"][0]
    assert row["complete_m15_bars"] == 2
    assert row["mfe_price"] == pytest.approx(9.8)
    assert row["mae_price"] == pytest.approx(10.2)


def test_m15_excursions_exclude_exit_bar_when_exit_time_equals_bar_open(tmp_path: Path):
    path = write_m15(tmp_path / "XAUUSD_15m.csv")
    trade = make_trade()
    trade = ClosedTrade(
        **{**trade.__dict__, "entry_time": datetime(2025, 1, 1, 10, 0),
           "exit_time": datetime(2025, 1, 1, 10, 45)}
    )
    expected_hash = __import__("hashlib").sha256(path.read_bytes()).hexdigest()
    report = AdvancedTradeAnalysisSystem().analyze(
        [trade], [], execution_data_path=path, expected_execution_sha256=expected_hash
    )
    row = report["excursion_analysis"]["per_trade"][0]
    assert row["complete_m15_bars"] == 2
    assert row["mfe_price"] == pytest.approx(9.8)
    assert row["mae_price"] == pytest.approx(10.2)


def test_m15_excursions_are_null_when_no_full_candle_fits_trade_lifetime(tmp_path: Path):
    path = write_m15(tmp_path / "XAUUSD_15m.csv")
    short_trade = make_trade()
    short_trade = ClosedTrade(
        **{**short_trade.__dict__, "entry_time": datetime(2025, 1, 1, 10, 7),
           "exit_time": datetime(2025, 1, 1, 10, 14)}
    )
    report = AdvancedTradeAnalysisSystem().analyze(
        [short_trade], [], execution_data_path=path,
        expected_execution_sha256=__import__("hashlib").sha256(path.read_bytes()).hexdigest(),
    )
    row = report["excursion_analysis"]["per_trade"][0]
    assert row["complete_m15_bars"] == 0
    assert row["mae_price"] is None
    assert row["mfe_price"] is None
    assert row["excursion_status"] == "NO_COMPLETE_M15_CANDLES"


def test_m15_excursions_refuse_a_dataset_hash_mismatch(tmp_path: Path):
    path = write_m15(tmp_path / "XAUUSD_15m.csv")
    report = AdvancedTradeAnalysisSystem().analyze(
        [make_trade()], [], execution_data_path=path, expected_execution_sha256="0" * 64
    )
    assert report["excursion_analysis"]["status"] == "SOURCE_HASH_MISMATCH"
    assert report["excursion_analysis"]["overall"]["trades_with_measurement"] == 0


def test_m15_excursions_are_not_calculated_without_provenance_hash(tmp_path: Path):
    path = write_m15(tmp_path / "XAUUSD_15m.csv")
    report = AdvancedTradeAnalysisSystem().analyze(
        [make_trade()], [], execution_data_path=path
    )
    assert report["excursion_analysis"]["status"] == "SOURCE_HASH_NOT_IN_PROVENANCE"
    assert report["excursion_analysis"]["source_hash_match_status"] == "NOT_PROVIDED"
    assert report["excursion_analysis"]["overall"]["trades_with_measurement"] == 0
    assert report["excursion_analysis"]["per_trade"][0]["mae_price"] is None


def test_saved_run_can_be_reanalyzed_from_report_events_and_source(tmp_path: Path):
    run_dir = tmp_path / "analysis-run"
    run_dir.mkdir()
    data_path = write_m15(tmp_path / "XAUUSD_15m.csv")
    ledger_path = run_dir / "events.jsonl"
    write_sample_ledger(ledger_path)
    trade = make_trade()
    report_document = {
        "instrument": "XAUUSD",
        "trades": [trade.to_dict()],
        "data_sources": {"execution": {"path": str(data_path), "sha256": __import__("hashlib").sha256(data_path.read_bytes()).hexdigest()}},
    }
    (run_dir / "report.json").write_text(json.dumps(report_document), encoding="utf-8")

    report = AdvancedTradeAnalysisSystem().analyze_saved_run(run_dir)

    assert report["run_id"] == "analysis-run"
    assert report["run_status"] == "COMPLETED"
    assert report["trade_summary"]["trades"] == 1
    assert report["trade_lineage"]["coverage_rate"] == 1.0
    assert report["excursion_analysis"]["source_hash_verified"] is True


def test_advanced_analysis_does_not_mutate_trades_or_input_files(tmp_path: Path):
    import hashlib

    data_path = write_m15(tmp_path / "XAUUSD_15m.csv")
    ledger_path = tmp_path / "events.jsonl"
    write_sample_ledger(ledger_path)
    trade = make_trade()
    data_before = hashlib.sha256(data_path.read_bytes()).hexdigest()
    ledger_before = hashlib.sha256(ledger_path.read_bytes()).hexdigest()
    before = trade.to_dict()

    AdvancedTradeAnalysisSystem().analyze_saved_run(
        _make_saved_run(tmp_path, trade, ledger_path, data_path)
    )

    assert trade.to_dict() == before
    assert hashlib.sha256(data_path.read_bytes()).hexdigest() == data_before
    assert hashlib.sha256(ledger_path.read_bytes()).hexdigest() == ledger_before


def _make_saved_run(root: Path, trade: ClosedTrade, ledger: Path, data: Path) -> Path:
    import hashlib
    run = root / "analysis-run"
    run.mkdir(exist_ok=True)
    document = {
        "instrument": "XAUUSD",
        "trades": [trade.to_dict()],
        "data_sources": {"execution": {"path": str(data), "sha256": hashlib.sha256(data.read_bytes()).hexdigest()}},
    }
    (run / "report.json").write_text(json.dumps(document), encoding="utf-8")
    # The caller already created the ledger in this directory if it exists.
    if ledger.parent != run:
        (run / "events.jsonl").write_bytes(ledger.read_bytes())
    return run


def test_analysis_cli_writes_new_report_and_refuses_overwrite(tmp_path: Path):
    from xauusd_bot.systems.analysis_cli import main

    run_dir = tmp_path / "analysis-run"
    run_dir.mkdir()
    data_path = write_m15(tmp_path / "XAUUSD_15m.csv")
    write_sample_ledger(run_dir / "events.jsonl")
    trade = make_trade()
    _make_saved_run(tmp_path, trade, run_dir / "events.jsonl", data_path)
    output = tmp_path / "analysis-output.json"

    assert main([str(run_dir), "--output", str(output)]) == 0
    assert json.loads(output.read_text(encoding="utf-8"))["strategy_feedback_enabled"] is False
    before = output.read_bytes()
    assert main([str(run_dir), "--output", str(output)]) == 2
    assert output.read_bytes() == before
