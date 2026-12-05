"""Regression tests for Phase 2.2 - M15 integrity, spacing and coverage semantics.

Every fixture is synthetic and lives in ``tmp_path``; no test reads or writes the
real dataset, ``config/default.yaml``, ``reports/``, ``state/`` or ``web_runs/``.

The tests exercise the production paths that produce the verdict: the excursion
scan in :class:`AdvancedTradeAnalysisSystem`, the verification-outcome and
warning helpers, the Web UI status classification and the CLI exit codes.
"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime
from pathlib import Path

import pytest

from xauusd_bot import systems
from xauusd_bot.broker import ClosedTrade
from xauusd_bot.systems import advanced_analysis
from xauusd_bot.systems.advanced_analysis import (
    ANALYSIS_SCHEMA_VERSION,
    AdvancedTradeAnalysisSystem,
    _nominal_wall_clock_slots,
    _verification_outcome,
    _verification_semantics,
    read_event_ledger,
)
from xauusd_bot.systems.analysis_cli import (
    EXIT_LEDGER_INTEGRITY,
    EXIT_OK,
    EXIT_SOURCE_VERIFICATION,
    main as analysis_main,
)
from xauusd_bot.systems.event_ledger import EventLedgerWriter
from xauusd_bot.webui.runner import (
    ANALYSIS_STATUS_COMPLETED,
    ANALYSIS_STATUS_DEGRADED,
    ANALYSIS_STATUS_INVALID,
    analysis_block,
    analysis_warnings,
    classify_analysis_status,
)

RUN_ID = "phase2-2-run"
HEADER = (
    "timestamp,bid_open,bid_high,bid_low,bid_close,bid_volume,"
    "ask_open,ask_high,ask_low,ask_close,ask_volume,spread_close"
)
ANALYZER = AdvancedTradeAnalysisSystem("Asia/Tehran")

#: A row is (timestamp, open, high, low, close); the Ask side adds ``spread``.
Row = tuple[str, float, float, float, float]


# --------------------------------------------------------------------------- #
# Fixtures
# --------------------------------------------------------------------------- #


def make_trade(
    *,
    order_id: str = "order-1",
    side: str = "BUY",
    entry_time: datetime = datetime(2025, 1, 1, 10, 7),
    exit_time: datetime = datetime(2025, 1, 1, 10, 53),
) -> ClosedTrade:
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
        entry_time=entry_time,
        exit_time=exit_time,
        exit_price=104.0,
        exit_reason="TAKE_PROFIT",
        gross_pnl=4.0,
        costs=0.0,
        net_pnl=4.0,
        reference_price=100.0,
        cycle_id="2025-01/2025-W01",
        monthly_level_id="M1",
        weekly_level_id="W1",
    )


def write_csv(path: Path, rows: list[Row], *, spread: float = 0.2) -> Path:
    with path.open("w", encoding="utf-8", newline="") as handle:
        handle.write(HEADER + "\n")
        for stamp, opening, high, low, close in rows:
            handle.write(
                f"{stamp},{opening},{high},{low},{close},1,"
                f"{opening + spread},{high + spread},{low + spread},{close + spread},1,{spread}\n"
            )
    return path


def stamps(*values: str) -> list[Row]:
    """Consecutive-price rows at the given timestamps (O100 H107 L93 C102)."""
    return [(value, 100, 107, 93, 102) for value in values]


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def completed_ledger(root: Path) -> tuple[list[dict], dict]:
    path = root / "events.jsonl"
    writer = EventLedgerWriter(path, run_id=RUN_ID, instrument="XAUUSD")
    writer.emit("RUN_STARTED", source_system="runner")
    writer.finish("COMPLETED")
    records, integrity = read_event_ledger(
        path, expected_run_id=RUN_ID, expected_instrument="XAUUSD"
    )
    assert integrity["valid"] is True
    return records, integrity


def document(
    root: Path,
    trades: list[ClosedTrade],
    execution: Path | None,
    *,
    expected_sha256: str | None = None,
    valid_ledger: bool = True,
) -> dict:
    """A real analysis document produced by the production analyzer."""
    records, integrity = completed_ledger(root)
    if not valid_ledger:
        records = []
        integrity = {
            "available": True,
            "valid": False,
            "integrity_status": "INCOMPLETE",
            "lifecycle_complete": False,
            "terminal_event": None,
            "terminal_event_present": False,
            "errors": ["Event Ledger has no terminal lifecycle event"],
        }
    return ANALYZER.analyze(
        trades,
        records,
        run_id=RUN_ID,
        run_status="COMPLETED",
        event_ledger_integrity=integrity,
        execution_data_path=execution,
        expected_execution_sha256=(
            expected_sha256 if expected_sha256 is not None else (sha256(execution) if execution else None)
        ),
    )


def excursion(root: Path, rows: list[Row], trades: list[ClosedTrade]) -> dict:
    root.mkdir(parents=True, exist_ok=True)
    execution = write_csv(root / "XAUUSD_15m.csv", rows)
    return document(root, trades, execution)["excursion_analysis"]


# --------------------------------------------------------------------------- #
# 1. Source integrity and timestamp handling
# --------------------------------------------------------------------------- #


def test_header_only_source_cannot_provide_an_m15_grid(tmp_path: Path):
    execution = write_csv(tmp_path / "XAUUSD_15m.csv", [])
    analysis = document(tmp_path, [make_trade()], execution)["excursion_analysis"]

    assert analysis["m15_spacing"]["status"] == "INSUFFICIENT_BARS_TO_VERIFY_SPACING"
    assert analysis["m15_spacing"]["bars_scanned"] == 0
    assert analysis["verification_outcome"] == "UNVERIFIED"
    assert analysis["per_trade"][0]["mae_price"] is None
    assert analysis["overall"]["trades_with_measurement"] == 0


def test_one_m15_bar_cannot_verify_spacing(tmp_path: Path):
    analysis = excursion(tmp_path, stamps("2025-01-01 10:15:00+00:00"), [make_trade()])

    assert analysis["m15_spacing"]["status"] == "INSUFFICIENT_BARS_TO_VERIFY_SPACING"
    assert analysis["m15_spacing"]["intervals_observed"] == 0
    # The audit's probe: one M15 bar must never be reported as VERIFIED.
    assert analysis["verification_outcome"] != "VERIFIED"
    assert analysis["verification_reason_code"] == "M15_BAR_SPACING_NOT_OBSERVABLE"


def test_two_adjacent_m15_bars_verify_the_grid_but_not_coverage(tmp_path: Path):
    analysis = excursion(
        tmp_path,
        stamps("2025-01-01 10:00:00+00:00", "2025-01-01 10:15:00+00:00"),
        [make_trade(entry_time=datetime(2025, 1, 1, 10, 0), exit_time=datetime(2025, 1, 1, 11, 0))],
    )

    assert analysis["m15_spacing"]["status"] == "VERIFIED_M15_SPACING"
    assert analysis["m15_spacing"]["intervals_exactly_15_minutes"] == 1
    # One eligible candle leaves no interval to observe, so coverage stays unknown.
    row = analysis["per_trade"][0]
    assert row["eligible_m15_bars"] == 1
    assert row["temporal_coverage_status"] == "SINGLE_ELIGIBLE_BAR"
    assert analysis["temporal_coverage"]["status"] == "UNKNOWN"
    assert analysis["verification_outcome"] == "UNVERIFIED"


def test_fully_consecutive_m15_bars_are_verified(tmp_path: Path):
    analysis = excursion(
        tmp_path,
        stamps(
            "2025-01-01 10:00:00+00:00",
            "2025-01-01 10:15:00+00:00",
            "2025-01-01 10:30:00+00:00",
            "2025-01-01 10:45:00+00:00",
        ),
        [make_trade()],
    )

    spacing = analysis["m15_spacing"]
    assert spacing["status"] == "VERIFIED_M15_SPACING"
    assert spacing["intervals_observed"] == 3
    assert spacing["intervals_exactly_15_minutes"] == 3
    assert spacing["observed_gap_count"] == 0
    assert analysis["temporal_coverage"]["status"] == "COMPLETE"
    assert analysis["verification_outcome"] == "VERIFIED"


def test_three_hourly_bars_are_not_verified(tmp_path: Path):
    """The audit's false-VERIFIED regression: hourly bars are not an M15 grid."""
    analysis = excursion(
        tmp_path,
        stamps(
            "2025-01-01 10:00:00+00:00",
            "2025-01-01 11:00:00+00:00",
            "2025-01-01 12:00:00+00:00",
        ),
        [make_trade(entry_time=datetime(2025, 1, 1, 10, 0), exit_time=datetime(2025, 1, 1, 13, 0))],
    )

    assert analysis["m15_spacing"]["status"] == "UNVERIFIED_M15_BAR_SPACING"
    assert analysis["m15_spacing"]["intervals_longer_than_15_minutes"] == 2
    assert analysis["verification_outcome"] == "UNVERIFIED"
    assert analysis["verification_reason_code"] == "M15_BAR_SPACING_UNVERIFIED"
    assert analysis["overall"]["trades_with_measurement"] == 0
    assert analysis["per_trade"][0]["mae_price"] is None


def test_mixed_consecutive_and_gapped_bars_keep_the_grid_verdict_and_count_gaps(tmp_path: Path):
    analysis = excursion(
        tmp_path,
        stamps(
            "2025-01-01 10:00:00+00:00",
            "2025-01-01 10:15:00+00:00",
            "2025-01-01 10:45:00+00:00",
            "2025-01-01 11:00:00+00:00",
        ),
        [make_trade(entry_time=datetime(2025, 1, 1, 10, 5), exit_time=datetime(2025, 1, 1, 11, 0))],
    )

    spacing = analysis["m15_spacing"]
    assert spacing["status"] == "VERIFIED_M15_SPACING"
    assert spacing["intervals_observed"] == 3
    assert spacing["intervals_exactly_15_minutes"] == 2
    assert spacing["intervals_longer_than_15_minutes"] == 1
    assert spacing["observed_gap_minutes"] == {"30": 1}
    assert spacing["largest_observed_interval_minutes"] == 30


def test_offset_aware_and_naive_timestamps_produce_the_same_grid(tmp_path: Path):
    aware = excursion(
        tmp_path / "aware",
        stamps("2025-01-01 10:00:00+00:00", "2025-01-01 10:15:00+00:00", "2025-01-01 10:30:00+00:00"),
        [make_trade()],
    )
    naive = excursion(
        tmp_path / "naive",
        stamps("2025-01-01 10:00:00", "2025-01-01 10:15:00", "2025-01-01 10:30:00"),
        [make_trade()],
    )

    assert aware["m15_spacing"]["status"] == naive["m15_spacing"]["status"]
    assert aware["per_trade"][0]["mae_price"] == naive["per_trade"][0]["mae_price"]
    assert aware["per_trade"][0]["complete_m15_bars"] == naive["per_trade"][0]["complete_m15_bars"]


def test_a_non_utc_offset_is_normalised_to_utc(tmp_path: Path):
    """10:00+03:00 is 07:00 UTC; the eligible bars must follow the UTC clock."""
    analysis = excursion(
        tmp_path,
        stamps(
            "2025-01-01 13:15:00+03:00",  # 10:15 UTC
            "2025-01-01 13:30:00+03:00",  # 10:30 UTC
        ),
        [make_trade()],
    )

    assert analysis["per_trade"][0]["complete_m15_bars"] == 2
    # Bid high 107 against the 100.0 entry price.
    assert analysis["per_trade"][0]["mfe_price"] == pytest.approx(7.0)


@pytest.mark.parametrize(
    "rows",
    [
        pytest.param(
            stamps("2025-01-01 10:00:00+00:00", "2025-01-01 10:00:00+00:00"),
            id="duplicate-timestamp",
        ),
        pytest.param(
            stamps("2025-01-01 10:15:00+00:00", "2025-01-01 10:00:00+00:00"),
            id="out-of-order",
        ),
        pytest.param(
            stamps("2025-01-01 10:00:00+00:00", "2025-01-01 10:07:00+00:00"),
            id="off-grid",
        ),
        pytest.param(
            [("not-a-timestamp", 100, 107, 93, 102)],
            id="invalid-timestamp",
        ),
    ],
)
def test_malformed_source_is_a_contained_analysis_error(tmp_path: Path, rows: list[Row]):
    analysis = excursion(tmp_path, rows, [make_trade()])

    # Never silently repaired, reordered or dropped: the scan reports the failure.
    assert analysis["status"] == "ANALYSIS_ERROR"
    assert analysis["verification_outcome"] == "ERROR"
    assert analysis["overall"]["trades_with_measurement"] == 0


def test_source_hash_mismatch_is_a_failed_verification(tmp_path: Path):
    execution = write_csv(tmp_path / "XAUUSD_15m.csv", stamps("2025-01-01 10:15:00+00:00"))
    analysis = document(
        tmp_path, [make_trade()], execution, expected_sha256="0" * 64
    )["excursion_analysis"]

    assert analysis["status"] == "SOURCE_HASH_MISMATCH"
    assert analysis["verification_outcome"] == "FAILED"
    assert analysis["source_hash_verified"] is False
    assert analysis["per_trade"][0]["mae_price"] is None


def test_a_source_that_changes_during_measurement_invalidates_every_value(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    execution = write_csv(
        tmp_path / "XAUUSD_15m.csv",
        stamps(
            "2025-01-01 10:15:00+00:00",
            "2025-01-01 10:30:00+00:00",
            "2025-01-01 10:45:00+00:00",
        ),
    )
    real = advanced_analysis._sha256_file
    calls = {"dataset": 0}

    def fake(path):
        if Path(path).name == "XAUUSD_15m.csv":
            calls["dataset"] += 1
            # The first hash is the real one (it must match provenance); the
            # re-hash after the scan reports a different file.
            return real(path) if calls["dataset"] == 1 else "b" * 64
        return real(path)

    monkeypatch.setattr(advanced_analysis, "_sha256_file", fake)
    analysis = document(tmp_path, [make_trade()], execution)["excursion_analysis"]

    assert calls["dataset"] >= 2
    assert analysis["status"] == "SOURCE_CHANGED_DURING_ANALYSIS"
    assert analysis["verification_outcome"] == "FAILED"
    row = analysis["per_trade"][0]
    assert row["mae_price"] is None and row["mfe_price"] is None
    assert row["complete_m15_bars"] == 0
    assert row["excursion_status"] == "SOURCE_CHANGED_DURING_ANALYSIS"


# --------------------------------------------------------------------------- #
# 2. Temporal gaps
# --------------------------------------------------------------------------- #


def test_one_unobserved_interval_inside_the_lifetime_is_reported_not_hidden(tmp_path: Path):
    analysis = excursion(
        tmp_path,
        stamps(
            "2025-01-01 10:00:00+00:00",
            "2025-01-01 10:15:00+00:00",
            "2025-01-01 10:45:00+00:00",
            "2025-01-01 11:00:00+00:00",
            "2025-01-01 11:15:00+00:00",
        ),
        [make_trade(entry_time=datetime(2025, 1, 1, 10, 5), exit_time=datetime(2025, 1, 1, 11, 20))],
    )

    row = analysis["per_trade"][0]
    assert row["eligible_m15_bars"] == 3
    assert row["eligible_non_m15_intervals"] == 1
    assert row["largest_internal_interval_minutes"] == 30
    assert row["nominal_wall_clock_slots"] == 4
    assert row["unobserved_nominal_slots"] == 1
    assert row["temporal_coverage_status"] == "OBSERVED_GAPS"
    # The calculated values are kept: a coverage limit is not a reason to erase them.
    assert row["mae_price"] is not None and row["mfe_price"] is not None
    assert analysis["temporal_coverage"]["status"] == "INCOMPLETE"
    assert analysis["temporal_coverage"]["trades_with_observed_internal_gap"] == 1
    assert analysis["verification_outcome"] == "UNVERIFIED"
    assert analysis["verification_reason_code"] == "TEMPORAL_COVERAGE_INCOMPLETE"


def test_multiple_unobserved_intervals_are_counted_individually(tmp_path: Path):
    analysis = excursion(
        tmp_path,
        stamps(
            "2025-01-01 10:00:00+00:00",
            "2025-01-01 10:15:00+00:00",
            "2025-01-01 10:45:00+00:00",
            "2025-01-01 11:30:00+00:00",
            "2025-01-01 11:45:00+00:00",
        ),
        [make_trade(entry_time=datetime(2025, 1, 1, 10, 5), exit_time=datetime(2025, 1, 1, 11, 50))],
    )

    row = analysis["per_trade"][0]
    assert row["eligible_non_m15_intervals"] == 2
    assert row["largest_internal_interval_minutes"] == 45
    assert analysis["m15_spacing"]["observed_gap_minutes"] == {"30": 1, "45": 1}


def test_a_long_internal_gap_keeps_the_measurement_and_marks_it_partial(tmp_path: Path):
    analysis = excursion(
        tmp_path,
        stamps(
            "2025-01-01 10:00:00+00:00",
            "2025-01-01 10:15:00+00:00",
            "2025-01-02 10:15:00+00:00",
            "2025-01-02 10:30:00+00:00",
        ),
        [make_trade(entry_time=datetime(2025, 1, 1, 10, 5), exit_time=datetime(2025, 1, 2, 10, 40))],
    )

    row = analysis["per_trade"][0]
    assert row["temporal_coverage_status"] == "OBSERVED_GAPS"
    assert row["largest_internal_interval_minutes"] == 1440
    assert analysis["m15_spacing"]["status"] == "VERIFIED_M15_SPACING"
    assert analysis["verification_outcome"] == "UNVERIFIED"


def test_a_gap_outside_the_trade_lifetime_does_not_degrade_the_measurement(tmp_path: Path):
    analysis = excursion(
        tmp_path,
        stamps(
            "2025-01-01 09:00:00+00:00",
            "2025-01-01 09:15:00+00:00",
            # 45 unobserved minutes, entirely before the trade opened.
            "2025-01-01 10:00:00+00:00",
            "2025-01-01 10:15:00+00:00",
            "2025-01-01 10:30:00+00:00",
            "2025-01-01 10:45:00+00:00",
        ),
        [make_trade(entry_time=datetime(2025, 1, 1, 10, 5), exit_time=datetime(2025, 1, 1, 11, 0))],
    )

    assert analysis["m15_spacing"]["observed_gap_count"] == 1
    row = analysis["per_trade"][0]
    assert row["temporal_coverage_status"] == "OBSERVED_CONTINUOUS"
    assert analysis["temporal_coverage"]["status"] == "COMPLETE"
    assert analysis["verification_outcome"] == "VERIFIED"


def test_a_weekend_scale_gap_is_an_unobserved_interval_not_a_missing_candle(tmp_path: Path):
    analysis = excursion(
        tmp_path,
        stamps(
            "2025-01-03 21:00:00+00:00",  # Friday
            "2025-01-05 22:00:00+00:00",  # Sunday
            "2025-01-05 22:15:00+00:00",
        ),
        [make_trade(entry_time=datetime(2025, 1, 3, 21, 5), exit_time=datetime(2025, 1, 5, 22, 30))],
    )

    spacing = analysis["m15_spacing"]
    assert spacing["largest_observed_interval_minutes"] == 2940
    assert spacing["observed_gap_minutes"] == {"2940": 1}
    # No closure vocabulary and no invented calendar: the interval is observed only.
    assert spacing["expected_market_availability"] == "UNKNOWN"
    assert analysis["temporal_coverage"]["expected_market_coverage"] == "UNKNOWN"
    assert "closure" not in json.dumps(analysis["m15_spacing"]).lower()


def test_a_multi_day_gap_is_classified_as_unknown_coverage(tmp_path: Path):
    analysis = excursion(
        tmp_path,
        stamps(
            "2025-01-01 10:00:00+00:00",
            "2025-01-01 10:15:00+00:00",
            "2025-01-04 10:15:00+00:00",
            "2025-01-04 10:30:00+00:00",
        ),
        [make_trade(entry_time=datetime(2025, 1, 1, 10, 5), exit_time=datetime(2025, 1, 4, 10, 40))],
    )

    row = analysis["per_trade"][0]
    assert row["temporal_coverage_status"] == "OBSERVED_GAPS"
    assert row["expected_market_coverage"] == "UNKNOWN"
    assert analysis["temporal_coverage"]["status"] == "INCOMPLETE"
    assert analysis["verification_outcome"] == "UNVERIFIED"


# --------------------------------------------------------------------------- #
# 3. Trade-level MAE/MFE and eligibility
# --------------------------------------------------------------------------- #


def test_no_eligible_candle_is_unavailable_but_not_a_verification_failure(tmp_path: Path):
    analysis = excursion(
        tmp_path,
        stamps(
            "2025-01-01 10:00:00+00:00",
            "2025-01-01 10:15:00+00:00",
            "2025-01-01 10:30:00+00:00",
        ),
        [make_trade(entry_time=datetime(2025, 1, 1, 10, 7), exit_time=datetime(2025, 1, 1, 10, 14))],
    )

    row = analysis["per_trade"][0]
    assert row["excursion_status"] == "NO_COMPLETE_M15_CANDLES"
    assert row["temporal_coverage_status"] == "NO_ELIGIBLE_BARS"
    assert row["mae_price"] is None and row["mfe_price"] is None
    assert analysis["verification_outcome"] == "VERIFIED"


def test_a_single_eligible_candle_leaves_coverage_unknown(tmp_path: Path):
    analysis = excursion(
        tmp_path,
        stamps(
            "2025-01-01 10:00:00+00:00",
            "2025-01-01 10:15:00+00:00",
            "2025-01-01 10:30:00+00:00",
        ),
        [make_trade(entry_time=datetime(2025, 1, 1, 10, 7), exit_time=datetime(2025, 1, 1, 10, 40))],
    )

    row = analysis["per_trade"][0]
    assert row["eligible_m15_bars"] == 1
    assert row["temporal_coverage_status"] == "SINGLE_ELIGIBLE_BAR"
    assert row["mae_price"] is not None
    assert analysis["temporal_coverage"]["status"] == "UNKNOWN"
    assert analysis["verification_outcome"] == "UNVERIFIED"


def test_consecutive_eligible_candles_are_complete_coverage(tmp_path: Path):
    analysis = excursion(
        tmp_path,
        stamps(
            "2025-01-01 10:00:00+00:00",
            "2025-01-01 10:15:00+00:00",
            "2025-01-01 10:30:00+00:00",
            "2025-01-01 10:45:00+00:00",
        ),
        [make_trade()],
    )

    row = analysis["per_trade"][0]
    assert row["eligible_m15_bars"] == 2
    assert row["eligible_adjacent_m15_pairs"] == 1
    assert row["nominal_wall_clock_slots"] == 2
    assert row["unobserved_nominal_slots"] == 0
    assert row["temporal_coverage_status"] == "OBSERVED_CONTINUOUS"
    assert analysis["verification_outcome"] == "VERIFIED"


def test_entry_bar_is_excluded_even_when_entry_equals_bar_open(tmp_path: Path):
    analysis = excursion(
        tmp_path,
        stamps(
            "2025-01-01 10:00:00+00:00",
            "2025-01-01 10:15:00+00:00",
            "2025-01-01 10:30:00+00:00",
        ),
        [make_trade(entry_time=datetime(2025, 1, 1, 10, 0), exit_time=datetime(2025, 1, 1, 10, 45))],
    )

    # 10:00 is the entry bar and is excluded; 10:15 and 10:30 both fit.
    assert analysis["per_trade"][0]["eligible_m15_bars"] == 2
    assert analysis["per_trade"][0]["eligible_adjacent_m15_pairs"] == 1


def test_exit_bar_is_excluded_when_it_ends_after_the_exit(tmp_path: Path):
    analysis = excursion(
        tmp_path,
        stamps(
            "2025-01-01 10:00:00+00:00",
            "2025-01-01 10:15:00+00:00",
            "2025-01-01 10:30:00+00:00",
            "2025-01-01 10:45:00+00:00",
        ),
        [make_trade(entry_time=datetime(2025, 1, 1, 10, 0), exit_time=datetime(2025, 1, 1, 10, 45))],
    )

    # 10:15 and 10:30 fit inside (10:00, 10:45]; 10:45 closes at 11:00 and is excluded.
    assert analysis["per_trade"][0]["eligible_m15_bars"] == 2


def test_buy_uses_bid_and_sell_uses_ask(tmp_path: Path):
    rows = [
        ("2025-01-01 10:00:00+00:00", 100, 120, 80, 100),
        ("2025-01-01 10:15:00+00:00", 100, 107, 93, 102),
        ("2025-01-01 10:30:00+00:00", 102, 110, 90, 101),
        ("2025-01-01 10:45:00+00:00", 101, 130, 70, 104),
    ]
    analysis = excursion(
        tmp_path,
        rows,
        [make_trade(side="BUY", order_id="buy"), make_trade(side="SELL", order_id="sell")],
    )
    by_order = {row["order_id"]: row for row in analysis["per_trade"]}

    # Bid high 110 / bid low 90 inside the lifetime; Ask is 0.2 higher.
    assert by_order["buy"]["mfe_price"] == pytest.approx(10.0)
    assert by_order["buy"]["mae_price"] == pytest.approx(10.0)
    # SELL: Ask low 90.2 gives favourable room, Ask high 110.2 adverse room.
    assert by_order["sell"]["mfe_price"] == pytest.approx(9.8)
    assert by_order["sell"]["mae_price"] == pytest.approx(10.2)


def test_nominal_wall_clock_slots_follow_the_quarter_hour_grid():
    from datetime import timedelta

    assert _nominal_wall_clock_slots(
        datetime(2025, 1, 1, 10, 0), datetime(2025, 1, 1, 10, 45)
    ) == 2
    assert _nominal_wall_clock_slots(
        datetime(2025, 1, 1, 10, 7), datetime(2025, 1, 1, 10, 53)
    ) == 2
    assert _nominal_wall_clock_slots(
        datetime(2025, 1, 1, 10, 7), datetime(2025, 1, 1, 10, 7) + timedelta(minutes=15)
    ) == 0
    assert _nominal_wall_clock_slots(
        datetime(2025, 1, 1, 10, 7), datetime(2025, 1, 1, 10, 6)
    ) == 0


# --------------------------------------------------------------------------- #
# 4. Verification semantics and propagation
# --------------------------------------------------------------------------- #


def test_verification_outcome_precedence_is_explicit():
    assert _verification_outcome({"status": "ANALYSIS_ERROR"}) == "ERROR"
    assert _verification_outcome({"status": "SOURCE_HASH_MISMATCH"}) == "FAILED"
    assert _verification_outcome({"status": "SOURCE_CHANGED_DURING_ANALYSIS"}) == "FAILED"
    assert _verification_outcome({"reason_code": "EXECUTION_DATA_MISSING"}) == "FAILED"
    assert _verification_outcome({"status": "SOURCE_LACKS_BID_ASK"}) == "SOURCE_UNSUPPORTED"
    assert _verification_outcome({"status": "SOURCE_HASH_NOT_IN_PROVENANCE"}) == "NOT_REQUESTED"
    assert _verification_outcome({"status": "UNAVAILABLE"}) == "NOT_AVAILABLE"
    assert _verification_outcome({"status": "NO_CLOSED_TRADES"}) == "NOT_AVAILABLE"
    # A verified hash alone is no longer sufficient, and missing spacing evidence
    # is never treated as passing verification.
    assert _verification_outcome({"status": "COMPLETED", "source_hash_verified": True}) == "UNVERIFIED"
    assert _verification_semantics(
        {"status": "COMPLETED", "source_hash_verified": True}
    ) == ("UNVERIFIED", "M15_SPACING_EVIDENCE_MISSING")
    assert _verification_semantics(
        {"status": "FINISHED", "source_hash_verified": True}
    ) == ("VERIFIED", None)
    assert _verification_outcome(
        {
            "status": "COMPLETED",
            "source_hash_verified": True,
            "m15_spacing": {"status": "VERIFIED_M15_SPACING"},
            "temporal_coverage": {"status": "COMPLETE"},
        }
    ) == "VERIFIED"
    # Spacing outranks coverage in the reported reason.
    assert _verification_semantics(
        {
            "status": "COMPLETED",
            "source_hash_verified": True,
            "m15_spacing": {"status": "UNVERIFIED_M15_BAR_SPACING"},
            "temporal_coverage": {"status": "INCOMPLETE"},
        }
    ) == ("UNVERIFIED", "M15_BAR_SPACING_UNVERIFIED")


def test_unverified_spacing_is_degraded_in_the_web_ui(tmp_path: Path):
    analysis_rows = stamps(
        "2025-01-01 10:00:00+00:00",
        "2025-01-01 11:00:00+00:00",
        "2025-01-01 12:00:00+00:00",
    )
    execution = write_csv(tmp_path / "XAUUSD_15m.csv", analysis_rows)
    doc = document(
        tmp_path,
        [make_trade(entry_time=datetime(2025, 1, 1, 10, 0), exit_time=datetime(2025, 1, 1, 13, 0))],
        execution,
    )

    assert doc["excursion_analysis"]["verification_outcome"] == "UNVERIFIED"
    assert classify_analysis_status(doc, written=True, error=None) == ANALYSIS_STATUS_DEGRADED

    block = analysis_block(doc, written=True, error=None)
    assert block["status"] == ANALYSIS_STATUS_DEGRADED
    assert block["ledger_valid"] is True
    assert any("M15 bar spacing could not be verified" in item for item in block["warnings"])


def test_incomplete_coverage_warns_without_claiming_the_values_are_absent(tmp_path: Path):
    execution = write_csv(
        tmp_path / "XAUUSD_15m.csv",
        stamps(
            "2025-01-01 10:00:00+00:00",
            "2025-01-01 10:15:00+00:00",
            "2025-01-01 10:45:00+00:00",
            "2025-01-01 11:00:00+00:00",
            "2025-01-01 11:15:00+00:00",
        ),
    )
    doc = document(
        tmp_path,
        [make_trade(entry_time=datetime(2025, 1, 1, 10, 5), exit_time=datetime(2025, 1, 1, 11, 20))],
        execution,
    )
    block = analysis_block(doc, written=True, error=None)
    warnings = " ".join(block["warnings"])

    assert block["status"] == ANALYSIS_STATUS_DEGRADED
    assert "temporal coverage is incomplete" in warnings
    assert "lower bound" in warnings
    # It must not claim the values are missing when they were calculated.
    assert "not measured" not in warnings
    assert doc["excursion_analysis"]["overall"]["trades_with_measurement"] == 1


def test_analysis_warnings_are_empty_only_for_a_verified_analysis(tmp_path: Path):
    execution = write_csv(
        tmp_path / "XAUUSD_15m.csv",
        stamps(
            "2025-01-01 10:00:00+00:00",
            "2025-01-01 10:15:00+00:00",
            "2025-01-01 10:30:00+00:00",
            "2025-01-01 10:45:00+00:00",
        ),
    )
    doc = document(tmp_path, [make_trade()], execution)

    status = classify_analysis_status(doc, written=True, error=None)
    assert status == ANALYSIS_STATUS_COMPLETED
    assert analysis_warnings(doc, status) == []

    unverified = json.loads(json.dumps(doc))
    unverified["excursion_analysis"]["verification_outcome"] = "UNVERIFIED"
    unverified["excursion_analysis"]["verification_warnings"] = ["explicit limitation"]
    assert analysis_warnings(unverified, ANALYSIS_STATUS_DEGRADED) == ["explicit limitation"]


def test_an_invalid_ledger_outranks_unverified_coverage(tmp_path: Path):
    execution = write_csv(
        tmp_path / "XAUUSD_15m.csv",
        stamps("2025-01-01 10:15:00+00:00", "2025-01-01 10:45:00+00:00"),
    )
    doc = document(
        tmp_path,
        [make_trade(entry_time=datetime(2025, 1, 1, 10, 5), exit_time=datetime(2025, 1, 1, 11, 0))],
        execution,
        valid_ledger=False,
    )

    assert doc["excursion_analysis"]["verification_outcome"] == "UNVERIFIED"
    assert classify_analysis_status(doc, written=True, error=None) == ANALYSIS_STATUS_INVALID


def test_the_trading_run_status_is_never_derived_from_the_analysis(tmp_path: Path):
    execution = write_csv(
        tmp_path / "XAUUSD_15m.csv",
        stamps("2025-01-01 10:15:00+00:00", "2025-01-01 10:45:00+00:00"),
    )
    doc = document(
        tmp_path,
        [make_trade(entry_time=datetime(2025, 1, 1, 10, 5), exit_time=datetime(2025, 1, 1, 11, 0))],
        execution,
    )

    assert doc["run_status"] == "COMPLETED"
    assert doc["strategy_feedback_enabled"] is False
    for run_status in ("COMPLETED", "ABORTED", "FAILED", "ABANDONED", "RUNNING"):
        probe = dict(doc)
        probe["run_status"] = run_status
        # The analysis status never reads or rewrites the run status.
        assert classify_analysis_status(probe, written=True, error=None) == (
            ANALYSIS_STATUS_DEGRADED
        )


def test_a_new_document_states_its_schema_version(tmp_path: Path):
    execution = write_csv(
        tmp_path / "XAUUSD_15m.csv",
        stamps("2025-01-01 10:15:00+00:00", "2025-01-01 10:30:00+00:00"),
    )
    doc = document(tmp_path, [make_trade()], execution)

    assert doc["schema_version"] == ANALYSIS_SCHEMA_VERSION == 2
    assert isinstance(doc["schema_version"], int)


def test_a_historical_document_without_the_new_fields_remains_readable():
    historical = {
        "event_ledger_integrity": {
            "valid": True,
            "integrity_status": "VALID_COMPLETED",
            "errors": [],
        },
        "excursion_analysis": {
            "status": "COMPLETED",
            "verification_outcome": "VERIFIED",
            "source_hash_verified": True,
            "overall": {"trades_with_measurement": 829},
            "per_trade": [{"order_id": "legacy", "mae_price": 1.0, "mfe_price": 2.0}],
        },
    }

    assert classify_analysis_status(historical, written=True, error=None) == (
        ANALYSIS_STATUS_COMPLETED
    )
    assert analysis_warnings(historical, ANALYSIS_STATUS_COMPLETED) == []
    block = analysis_block(historical, written=True, error=None)
    assert block["status"] == ANALYSIS_STATUS_COMPLETED
    # A missing schema_version is not invented or required by any reader.
    assert "schema_version" not in historical


# --------------------------------------------------------------------------- #
# 5. CLI contract
# --------------------------------------------------------------------------- #


def write_run(
    root: Path,
    execution: Path,
    trades: list[ClosedTrade],
    *,
    ledger_terminal: str | None = "COMPLETED",
) -> Path:
    run_dir = root / RUN_ID
    run_dir.mkdir(parents=True, exist_ok=True)
    writer = EventLedgerWriter(
        run_dir / "events.jsonl", run_id=RUN_ID, instrument="XAUUSD"
    )
    writer.emit("RUN_STARTED", source_system="runner")
    if ledger_terminal is None:
        writer.close()
    else:
        writer.finish(ledger_terminal)
    (run_dir / "report.json").write_text(
        json.dumps(
            {
                "instrument": "XAUUSD",
                "trades": [trade.to_dict() for trade in trades],
                "data_sources": {
                    "execution": {"path": str(execution), "sha256": sha256(execution)}
                },
            }
        ),
        encoding="utf-8",
    )
    return run_dir


def test_cli_exits_zero_and_prints_a_notice_for_unverified_coverage(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
):
    execution = write_csv(
        tmp_path / "XAUUSD_15m.csv",
        stamps(
            "2025-01-01 10:00:00+00:00",
            "2025-01-01 10:15:00+00:00",
            "2025-01-01 10:45:00+00:00",
            "2025-01-01 11:00:00+00:00",
        ),
    )
    run_dir = write_run(
        tmp_path,
        execution,
        [make_trade(entry_time=datetime(2025, 1, 1, 10, 5), exit_time=datetime(2025, 1, 1, 11, 0))],
    )
    output = tmp_path / "report.json"

    code = analysis_main([str(run_dir), "--output", str(output)])

    assert code == EXIT_OK
    document_written = json.loads(output.read_text(encoding="utf-8"))
    assert document_written["excursion_analysis"]["verification_outcome"] == "UNVERIFIED"
    captured = capsys.readouterr()
    assert "not fully verified" in captured.err


def test_cli_spacing_failure_still_exits_zero(tmp_path: Path):
    execution = write_csv(
        tmp_path / "XAUUSD_15m.csv",
        stamps("2025-01-01 10:00:00+00:00", "2025-01-01 11:00:00+00:00"),
    )
    run_dir = write_run(
        tmp_path,
        execution,
        [make_trade(entry_time=datetime(2025, 1, 1, 10, 0), exit_time=datetime(2025, 1, 1, 12, 0))],
    )

    assert analysis_main([str(run_dir)]) == EXIT_OK


def test_cli_source_mismatch_keeps_exit_code_four(tmp_path: Path):
    execution = write_csv(
        tmp_path / "XAUUSD_15m.csv",
        stamps("2025-01-01 10:15:00+00:00", "2025-01-01 10:30:00+00:00"),
    )
    run_dir = write_run(tmp_path, execution, [make_trade()])
    report = json.loads((run_dir / "report.json").read_text(encoding="utf-8"))
    report["data_sources"]["execution"]["sha256"] = "0" * 64
    (run_dir / "report.json").write_text(json.dumps(report), encoding="utf-8")

    assert analysis_main([str(run_dir)]) == EXIT_SOURCE_VERIFICATION


def test_cli_invalid_ledger_keeps_exit_code_three(tmp_path: Path):
    execution = write_csv(
        tmp_path / "XAUUSD_15m.csv",
        stamps("2025-01-01 10:15:00+00:00", "2025-01-01 10:30:00+00:00"),
    )
    run_dir = write_run(tmp_path, execution, [make_trade()], ledger_terminal=None)

    assert analysis_main([str(run_dir)]) == EXIT_LEDGER_INTEGRITY


def test_analysis_module_exposes_the_status_constants_used_by_the_report():
    assert systems.advanced_analysis.M15_SPACING_VERIFIED == "VERIFIED_M15_SPACING"
    assert "UNVERIFIED_M15_BAR_SPACING" in systems.advanced_analysis.M15_SPACING_STATUSES
    assert systems.advanced_analysis.TEMPORAL_COVERAGE_OBSERVED_GAPS in (
        systems.advanced_analysis.TEMPORAL_COVERAGE_STATUSES
    )
