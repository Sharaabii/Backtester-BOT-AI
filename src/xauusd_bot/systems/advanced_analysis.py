"""Read-only, post-run analysis of Event Ledger, trades and M15 excursions.

This module is deliberately downstream of execution. It imports only the
immutable ClosedTrade record type, not Strategy, BotState, order planning or an
execution broker, and exposes no mutation API. Excursion figures are M15 OHLC
estimates based only on complete M15 candles fully contained inside a trade's
open interval; partial entry/exit candles are excluded.
"""

from __future__ import annotations

import csv
import hashlib
import json
import math
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from statistics import median
from typing import Any, Mapping, Sequence
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from ..broker import ClosedTrade
from ..market_data import BidAskCandle, Candle
from ..streaming import BAR_INTERVAL, CompletedCandleEvent, CsvReplayFeed


EVENT_SCHEMA_VERSION = 1
#: Version of the Advanced Trade Analysis *document* schema. It is independent of
#: ``analysis_version`` (the identifier of the analysis method itself) and of
#: ``EVENT_SCHEMA_VERSION`` (the Event Ledger record schema). Artifacts written
#: before this field existed are historical documents: see the compatibility
#: section of ``docs/ADVANCED_TRADE_ANALYSIS_PHASE2.md``.
#: Version 2 (Phase 2.2) adds explicit M15 spacing/continuity diagnostics, a
#: per-trade temporal-coverage verdict and a narrowed ``VERIFIED`` outcome; the
#: added keys are optional for readers, so version-1 documents stay readable.
ANALYSIS_SCHEMA_VERSION = 2
TERMINAL_EVENT_TYPES = {"RUN_COMPLETED", "RUN_ABORTED", "RUN_FAILED", "RUN_ABANDONED"}

#: Machine-readable Event Ledger lifecycle classification. ``valid`` is true only
#: for a ledger whose single recognised terminal lifecycle event is present and is
#: the last record; an empty, truncated or otherwise unterminated ledger is never
#: reported as valid. An aborted run is a legitimate terminal state, so a ledger
#: ending in ``RUN_ABORTED`` is valid and remains analysable.
LEDGER_STATUS_VALID_COMPLETED = "VALID_COMPLETED"
LEDGER_STATUS_VALID_ABORTED = "VALID_ABORTED"
LEDGER_STATUS_VALID_FAILED = "VALID_FAILED"
LEDGER_STATUS_VALID_ABANDONED = "VALID_ABANDONED"
LEDGER_STATUS_INCOMPLETE = "INCOMPLETE"
LEDGER_STATUS_CORRUPTED = "CORRUPTED"
LEDGER_STATUS_EMPTY = "EMPTY"
LEDGER_STATUS_UNAVAILABLE = "UNAVAILABLE"
LEDGER_STATUS_RUN_STATUS_MISMATCH = "RUN_STATUS_MISMATCH"
_VALID_STATUS_BY_TERMINAL = {
    "RUN_COMPLETED": LEDGER_STATUS_VALID_COMPLETED,
    "RUN_ABORTED": LEDGER_STATUS_VALID_ABORTED,
    "RUN_FAILED": LEDGER_STATUS_VALID_FAILED,
    "RUN_ABANDONED": LEDGER_STATUS_VALID_ABANDONED,
}
VALID_LEDGER_STATUSES = frozenset(_VALID_STATUS_BY_TERMINAL.values())
#: Run-metadata status values that must agree with the ledger's terminal event.
_TERMINAL_BY_RUN_STATUS = {
    "COMPLETED": "RUN_COMPLETED",
    "ABORTED": "RUN_ABORTED",
    "FAILED": "RUN_FAILED",
    "ABANDONED": "RUN_ABANDONED",
}

#: Execution-dataset price bases. BUY excursions need Bid extremes and SELL
#: excursions need Ask extremes, so a single-price OHLC file can never be used as
#: a substitute for either side.
PRICE_SOURCE_BID_ASK = "BID_ASK"
PRICE_SOURCE_SINGLE_PRICE = "SINGLE_PRICE"
PRICE_SOURCE_INCOMPLETE_BID_ASK = "INCOMPLETE_BID_ASK"
PRICE_SOURCE_EMPTY = "EMPTY_HEADER"
BID_ASK_REQUIRED_COLUMNS = (
    "timestamp",
    "bid_open",
    "bid_high",
    "bid_low",
    "bid_close",
    "ask_open",
    "ask_high",
    "ask_low",
    "ask_close",
)
#: Prefix of rule codes that assert a candidate was legal (``VALID_CONFLUENCE``,
#: ``VALID_STANDALONE_MONTHLY``). They are validity classifications, not causes.
VALIDITY_CODE_PREFIX = "VALID_"

#: M15 feed-cadence verdicts. They describe the *observed* candle grid only: an
#: interval longer than 15 minutes proves a temporal interval between two observed
#: candles; it never proves that a tradable candle should have existed in it.
M15_SPACING_VERIFIED = "VERIFIED_M15_SPACING"
M15_SPACING_UNVERIFIED = "UNVERIFIED_M15_BAR_SPACING"
M15_SPACING_INSUFFICIENT = "INSUFFICIENT_BARS_TO_VERIFY_SPACING"
M15_SPACING_STATUSES = frozenset(
    {M15_SPACING_VERIFIED, M15_SPACING_UNVERIFIED, M15_SPACING_INSUFFICIENT}
)

#: Per-trade observed temporal-coverage verdicts. ``OBSERVED_GAPS`` means at least
#: one interval between two eligible candles inside the trade lifetime is longer
#: than 15 minutes; it does not claim that a candle is missing.
TEMPORAL_COVERAGE_OBSERVED_CONTINUOUS = "OBSERVED_CONTINUOUS"
TEMPORAL_COVERAGE_OBSERVED_GAPS = "OBSERVED_GAPS"
TEMPORAL_COVERAGE_SINGLE_BAR = "SINGLE_ELIGIBLE_BAR"
TEMPORAL_COVERAGE_NO_BARS = "NO_ELIGIBLE_BARS"
TEMPORAL_COVERAGE_STATUSES = frozenset(
    {
        TEMPORAL_COVERAGE_OBSERVED_CONTINUOUS,
        TEMPORAL_COVERAGE_OBSERVED_GAPS,
        TEMPORAL_COVERAGE_SINGLE_BAR,
        TEMPORAL_COVERAGE_NO_BARS,
    }
)

#: Aggregate observed-coverage verdict across the measured trades.
COVERAGE_COMPLETE = "COMPLETE"
COVERAGE_INCOMPLETE = "INCOMPLETE"
COVERAGE_UNKNOWN = "UNKNOWN"

#: Expected market availability is never assumed: no authoritative broker or
#: session calendar is available to this analysis, so it stays explicitly unknown.
EXPECTED_MARKET_COVERAGE_UNKNOWN = "UNKNOWN"
_EXPECTED_COVERAGE_BASIS = (
    "no authoritative broker or session calendar is available to the analysis, and "
    "a calendar derived from this same dataset is not independent evidence; "
    "expected market availability is therefore reported as UNKNOWN rather than guessed"
)

EXCURSION_STATUS_SOURCE_LACKS_BID_ASK = "SOURCE_LACKS_BID_ASK"
EXCURSION_REASON_SOURCE_LACKS_BID_ASK = "SOURCE_LACKS_BID_ASK"


class AdvancedAnalysisError(ValueError):
    """Stored run artifacts or source data cannot be analyzed safely."""


def _utc_naive(value: datetime | str) -> datetime:
    if isinstance(value, str):
        text = value.strip()
        if not text:
            raise ValueError("timestamp is empty")
        value = datetime.fromisoformat(text.replace("Z", "+00:00"))
    if value.tzinfo is None:
        return value
    return value.astimezone(timezone.utc).replace(tzinfo=None)


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def read_event_ledger(
    path: str | Path,
    *,
    expected_run_id: str | None = None,
    expected_instrument: str | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Read and validate a Phase-1 append-only JSONL ledger without modifying it."""
    target = Path(path)
    if not target.is_file():
        raise AdvancedAnalysisError(f"Event Ledger does not exist: {target}")

    records: list[dict[str, Any]] = []
    run_id = expected_run_id
    instrument = expected_instrument
    terminal: str | None = None
    event_counts: Counter[str] = Counter()
    errors: list[str] = []
    try:
        with target.open("r", encoding="utf-8", newline="") as handle:
            for line_number, raw in enumerate(handle, start=1):
                if not raw.endswith("\n"):
                    errors.append(f"line {line_number}: incomplete final JSONL record")
                    break
                try:
                    record = json.loads(raw)
                except json.JSONDecodeError as exc:
                    errors.append(f"line {line_number}: invalid JSON ({exc.msg})")
                    break
                if not isinstance(record, dict):
                    errors.append(f"line {line_number}: record must be a JSON object")
                    break
                current_run = record.get("run_id")
                current_instrument = record.get("instrument")
                if not isinstance(current_run, str) or not current_run:
                    errors.append(f"line {line_number}: missing run_id")
                    break
                if run_id is None:
                    run_id = current_run
                if current_run != run_id:
                    if (
                        expected_run_id is not None
                        and run_id == expected_run_id
                        and not records
                    ):
                        # No earlier record set a run_id, so nothing was mixed:
                        # this ledger simply belongs to a different run.
                        errors.append(
                            f"line {line_number}: ledger run_id {current_run!r} does not "
                            f"match the requested run_id {expected_run_id!r}"
                        )
                    else:
                        errors.append(
                            f"line {line_number}: mixed run_id {current_run!r} "
                            f"(earlier records use {run_id!r})"
                        )
                    break
                if not isinstance(current_instrument, str) or not current_instrument:
                    errors.append(f"line {line_number}: missing instrument")
                    break
                if instrument is None:
                    instrument = current_instrument
                if current_instrument != instrument:
                    errors.append(f"line {line_number}: mixed instrument {current_instrument!r}")
                    break
                expected_sequence = len(records) + 1
                if record.get("schema_version") != EVENT_SCHEMA_VERSION:
                    errors.append(f"line {line_number}: unsupported schema_version")
                    break
                if record.get("sequence") != expected_sequence:
                    errors.append(
                        f"line {line_number}: sequence {record.get('sequence')!r} "
                        f"does not equal {expected_sequence}"
                    )
                    break
                if record.get("event_id") != f"{run_id}:{expected_sequence:09d}":
                    errors.append(f"line {line_number}: event_id does not match run/sequence")
                    break
                if not isinstance(record.get("event_type"), str) or not record["event_type"]:
                    errors.append(f"line {line_number}: missing event_type")
                    break
                if not isinstance(record.get("payload", {}), dict):
                    errors.append(f"line {line_number}: payload must be an object")
                    break
                event_type = record["event_type"].upper()
                if terminal is not None:
                    if event_type in TERMINAL_EVENT_TYPES:
                        errors.append(
                            f"line {line_number}: duplicate terminal event {event_type} "
                            f"after {terminal}"
                        )
                    else:
                        errors.append(f"line {line_number}: event found after terminal event")
                    break
                if event_type in TERMINAL_EVENT_TYPES:
                    terminal = event_type
                event_counts[event_type] += 1
                records.append(record)
    except (OSError, UnicodeDecodeError) as exc:
        raise AdvancedAnalysisError(f"could not read Event Ledger {target}: {exc}") from exc

    if expected_run_id and run_id != expected_run_id:
        errors.append("ledger run_id does not match requested run directory")
    if expected_instrument and instrument != expected_instrument:
        errors.append("ledger instrument does not match report")

    # Lifecycle classification. A ledger is only valid when every record is
    # sound *and* exactly one recognised terminal event closed the run.
    if errors:
        integrity_status = LEDGER_STATUS_CORRUPTED
    elif not records:
        integrity_status = LEDGER_STATUS_EMPTY
        errors.append("Event Ledger contains no records; the run has no lifecycle")
    elif terminal is None:
        integrity_status = LEDGER_STATUS_INCOMPLETE
        errors.append(
            "Event Ledger has no terminal lifecycle event "
            f"({'/'.join(sorted(TERMINAL_EVENT_TYPES))}); the run did not finish cleanly"
        )
    else:
        integrity_status = _VALID_STATUS_BY_TERMINAL[terminal]
    valid = not errors
    integrity = {
        "available": True,
        "valid": valid,
        "integrity_status": integrity_status,
        "lifecycle_complete": bool(valid and terminal is not None),
        "completeness": (
            "UNTERMINATED" if terminal is None else "TERMINATED"
        ),
        "path": str(target),
        "size_bytes": target.stat().st_size,
        "sha256": _sha256_file(target),
        "run_id": run_id,
        "instrument": instrument,
        "event_count": len(records),
        "first_sequence": records[0]["sequence"] if records else None,
        "last_sequence": records[-1]["sequence"] if records else None,
        "terminal_event": terminal,
        "terminal_event_present": terminal is not None,
        "terminal_event_sequence": records[-1]["sequence"] if valid and records else None,
        "expected_terminal_events": sorted(TERMINAL_EVENT_TYPES),
        "event_type_counts": dict(sorted(event_counts.items())),
        "errors": errors,
    }
    return (records if integrity["valid"] else []), integrity


def _trade_stats(trades: Sequence[ClosedTrade]) -> dict[str, Any]:
    """Descriptive P/L statistics on one documented, consistent basis.

    ``gross_profit`` is the sum of the **net** P&L of winning trades,
    ``gross_loss`` is the absolute value of the summed **net** P&L of losing
    trades, and ``profit_factor`` is exactly ``gross_profit / gross_loss``. Net
    P&L already includes the modelled spread/commission/slippage/swap costs, so
    all three figures share the same financial basis (the one
    ``metrics.compute_metrics`` uses for ``profit_factor``).

    ``gross_pnl`` is the separate before-cost total: the sum of every trade's
    ``gross_pnl``, which is what ``metrics.compute_metrics`` calls
    ``gross_profit``. It is deliberately *not* the winning-trade total.

    Undefined profit factor (no losing trade, or no trades at all) is reported as
    ``None`` with ``profit_factor_defined == False``; no NaN or Infinity is ever
    emitted. A non-finite source value aborts the analysis instead of producing
    invalid JSON.
    """
    nets: list[float] = []
    grosses: list[float] = []
    costs: list[float] = []
    for item in trades:
        net = float(item.net_pnl)
        gross = float(item.gross_pnl)
        cost = float(getattr(item, "costs", 0.0))
        for value, name in ((net, "net_pnl"), (gross, "gross_pnl"), (cost, "costs")):
            if not math.isfinite(value):
                raise AdvancedAnalysisError(
                    f"closed trade {getattr(item, 'order_id', '?')!r} has a "
                    f"non-finite {name}; statistics cannot be computed"
                )
        nets.append(net)
        grosses.append(gross)
        costs.append(cost)
    wins = [value for value in nets if value > 0]
    losses = [value for value in nets if value < 0]
    breakeven = len(nets) - len(wins) - len(losses)
    gross_profit = sum(wins)
    gross_loss = abs(sum(losses))
    net_total = sum(nets)
    return {
        "trades": len(trades),
        "wins": len(wins),
        "losses": len(losses),
        "breakeven": breakeven,
        "win_rate": round(len(wins) / len(nets), 6) if nets else None,
        "net_pnl": round(net_total, 6),
        "gross_profit": round(gross_profit, 6),
        "gross_loss": round(gross_loss, 6),
        "gross_pnl": round(sum(grosses), 6),
        "costs": round(sum(costs), 6),
        "profit_factor": round(gross_profit / gross_loss, 6) if gross_loss else None,
        "profit_factor_defined": bool(gross_loss),
        "average_net_pnl": round(net_total / len(nets), 6) if nets else None,
    }


def _classify_price_source(path: Path) -> dict[str, Any]:
    """Classify an execution dataset's price basis from its header row.

    MAE/MFE must use the executable side of the quote: Bid for BUY and Ask for
    SELL. Only a complete Bid/Ask file provides both, so a single-price file (or
    a truncated Bid/Ask header) is reported as unsupported instead of being
    silently measured from generic OHLC.
    """
    try:
        with path.open("r", encoding="utf-8", newline="") as handle:
            header = next(csv.reader(handle), None)
    except (OSError, UnicodeDecodeError, csv.Error) as exc:
        raise AdvancedAnalysisError(
            f"could not read the execution dataset header {path}: {exc}"
        ) from exc
    if not header:
        return {
            "kind": PRICE_SOURCE_EMPTY,
            "reason": "the execution dataset has no header row, so no price side is known",
            "missing_columns": list(BID_ASK_REQUIRED_COLUMNS),
            "missing_price_sides": ["BID", "ASK"],
        }
    columns = [str(name).strip().lower() for name in header]
    if not columns or columns[0] != "timestamp":
        return {
            "kind": PRICE_SOURCE_SINGLE_PRICE,
            "reason": (
                "the execution dataset has a single OHLC price series and no Bid/Ask "
                "columns, so BUY (Bid) and SELL (Ask) excursions cannot be measured"
            ),
            "missing_columns": list(BID_ASK_REQUIRED_COLUMNS),
            "missing_price_sides": ["BID", "ASK"],
        }
    missing = [name for name in BID_ASK_REQUIRED_COLUMNS if name not in columns]
    if missing:
        missing_sides: list[str] = []
        if any(name.startswith("bid_") for name in missing):
            missing_sides.append("BID")
        if any(name.startswith("ask_") for name in missing):
            missing_sides.append("ASK")
        return {
            "kind": PRICE_SOURCE_INCOMPLETE_BID_ASK,
            "reason": "the execution dataset header is missing required Bid/Ask columns",
            "missing_columns": missing,
            "missing_price_sides": missing_sides or ["BID", "ASK"],
        }
    return {"kind": PRICE_SOURCE_BID_ASK, "missing_columns": [], "missing_price_sides": []}


#: Reason codes attached to an ``UNVERIFIED`` verification outcome.
VERIFICATION_REASON_SPACING_UNVERIFIED = "M15_BAR_SPACING_UNVERIFIED"
VERIFICATION_REASON_SPACING_INSUFFICIENT = "M15_BAR_SPACING_NOT_OBSERVABLE"
VERIFICATION_REASON_COVERAGE_INCOMPLETE = "TEMPORAL_COVERAGE_INCOMPLETE"
VERIFICATION_REASON_HASH_ONLY = "SOURCE_HASH_NOT_VERIFIED"
VERIFICATION_REASON_SPACING_UNREPORTED = "M15_SPACING_EVIDENCE_MISSING"


def _sub_block(meta: Mapping[str, Any], name: str) -> Mapping[str, Any]:
    value = meta.get(name)
    return value if isinstance(value, Mapping) else {}


def _verification_semantics(meta: Mapping[str, Any]) -> tuple[str, str | None]:
    """Verification outcome plus the specific reason it is not ``VERIFIED``.

    ``FAILED`` means a requested/provenance-backed verification could not be
    satisfied (mismatch, a source that changed mid-analysis, or a missing file);
    ``SOURCE_UNSUPPORTED`` means the file is intact but cannot supply the required
    Bid/Ask sides; ``NOT_REQUESTED``/``NOT_AVAILABLE`` describe legitimately
    absent work.

    ``VERIFIED`` is deliberately **narrow**. A matching dataset hash proves file
    identity only, and the presence of one adjacent 15-minute pair proves the feed
    cadence only, so neither is sufficient on its own: the observed candle grid
    must be verifiable *and* the trades that were measured must show no observed
    internal gap. When either condition is unmet the measurements are kept but the
    outcome is ``UNVERIFIED``.
    """
    status = str(meta.get("status") or "")
    reason_code = str(meta.get("reason_code") or "")
    if status == "ANALYSIS_ERROR":
        return "ERROR", str(meta.get("reason") or "analysis error") or None
    if status in {"SOURCE_HASH_MISMATCH", "SOURCE_CHANGED_DURING_ANALYSIS"}:
        return "FAILED", status
    if reason_code == "EXECUTION_DATA_MISSING":
        return "FAILED", "EXECUTION_DATA_MISSING"
    if status == EXCURSION_STATUS_SOURCE_LACKS_BID_ASK:
        return "SOURCE_UNSUPPORTED", EXCURSION_REASON_SOURCE_LACKS_BID_ASK
    if status == "SOURCE_HASH_NOT_IN_PROVENANCE":
        return "NOT_REQUESTED", "PROVENANCE_HASH_MISSING"
    if status in {"UNAVAILABLE", "NO_CLOSED_TRADES"}:
        return "NOT_AVAILABLE", reason_code or status

    spacing = _sub_block(meta, "m15_spacing")
    spacing_status = str(spacing.get("status") or "")
    if spacing_status == M15_SPACING_UNVERIFIED:
        return "UNVERIFIED", VERIFICATION_REASON_SPACING_UNVERIFIED
    if spacing_status == M15_SPACING_INSUFFICIENT:
        return "UNVERIFIED", VERIFICATION_REASON_SPACING_INSUFFICIENT
    if not spacing and status == "COMPLETED":
        # A measurement was produced without any spacing evidence. Absent evidence
        # is never treated as passing verification.
        return "UNVERIFIED", VERIFICATION_REASON_SPACING_UNREPORTED

    coverage = _sub_block(meta, "temporal_coverage")
    coverage_status = str(coverage.get("status") or "")
    if coverage_status in {COVERAGE_INCOMPLETE, COVERAGE_UNKNOWN}:
        return "UNVERIFIED", VERIFICATION_REASON_COVERAGE_INCOMPLETE

    if meta.get("source_hash_verified"):
        return "VERIFIED", None
    return "UNVERIFIED", VERIFICATION_REASON_HASH_ONLY


def _verification_outcome(meta: Mapping[str, Any]) -> str:
    """The verification outcome alone (see :func:`_verification_semantics`)."""
    return _verification_semantics(meta)[0]


def _verification_warnings(meta: Mapping[str, Any], outcome: str) -> list[str]:
    """Operator-facing sentences for an outcome that is not plainly ``VERIFIED``.

    These are the single source of truth for the Web UI, the CLI notice and the
    JSON document, so the three can never describe the same analysis differently.
    """
    if outcome != "UNVERIFIED":
        return []
    warnings: list[str] = []
    spacing = _sub_block(meta, "m15_spacing")
    spacing_status = str(spacing.get("status") or "")
    if spacing_status == M15_SPACING_UNVERIFIED:
        warnings.append(
            "M15 bar spacing could not be verified: the observed feed does not "
            "advance on the 15-minute grid "
            f"({spacing.get('intervals_exactly_15_minutes', 0)} interval(s) exactly "
            f"15 minutes, {spacing.get('intervals_longer_than_15_minutes', 0)} longer, "
            f"{spacing.get('intervals_shorter_than_15_minutes', 0)} shorter, "
            f"{spacing.get('off_grid_intervals', 0)} off-grid). "
            "MAE/MFE values are withheld rather than estimated."
        )
    elif spacing_status == M15_SPACING_INSUFFICIENT:
        warnings.append(
            "M15 bar spacing could not be verified: fewer than two candles were "
            f"observed ({spacing.get('bars_scanned', 0)}), so no "
            "candle interval exists to verify. MAE/MFE values are withheld rather "
            "than estimated."
        )
    coverage = _sub_block(meta, "temporal_coverage")
    coverage_status = str(coverage.get("status") or "")
    if coverage_status == COVERAGE_INCOMPLETE:
        warnings.append(
            "MAE/MFE were calculated from the observed M15 candles, but temporal "
            f"coverage is incomplete: {coverage.get('trades_with_observed_internal_gap', 0)} "
            f"of {coverage.get('trades_measured', 0)} measured trades contain an "
            f"observed interval longer than 15 minutes (largest "
            f"{coverage.get('largest_observed_internal_interval_minutes', 0)} minutes). "
            "The values are a lower bound over the observed candles, not a verified "
            "complete-lifetime measurement; the intervals cannot be classified as "
            "market closures or data loss without an authoritative broker calendar."
        )
    elif coverage_status == COVERAGE_UNKNOWN:
        warnings.append(
            "MAE/MFE were calculated, but temporal coverage could not be established: "
            f"{coverage.get('trades_single_eligible_bar', 0)} measured trade(s) contain "
            "only a single eligible candle, so no interval between candles is observable."
        )
    return warnings


def _derived_integrity(events: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Integrity summary for callers that pass raw events without a ledger read.

    Even without a file-level verification the lifecycle rule still applies: only
    a record set whose last event is a recognised terminal event counts as valid.
    """
    if not events:
        return {
            "available": False,
            "valid": False,
            "integrity_status": LEDGER_STATUS_UNAVAILABLE,
            "lifecycle_complete": False,
            "event_count": 0,
            "terminal_event": None,
            "terminal_event_present": False,
            "errors": ["Event Ledger not supplied"],
        }
    terminal = str(events[-1].get("event_type") or "").upper()
    terminated = terminal in TERMINAL_EVENT_TYPES
    return {
        "available": True,
        "valid": terminated,
        "integrity_status": (
            _VALID_STATUS_BY_TERMINAL[terminal] if terminated else LEDGER_STATUS_INCOMPLETE
        ),
        "lifecycle_complete": terminated,
        "event_count": len(events),
        "terminal_event": terminal if terminated else None,
        "terminal_event_present": terminated,
        "errors": [] if terminated else [
            "Event Ledger has no terminal lifecycle event; the run did not finish cleanly"
        ],
    }


def _grouped_trade_stats(
    trades: Sequence[ClosedTrade], key_function,
) -> dict[str, dict[str, Any]]:
    grouped: dict[str, list[ClosedTrade]] = defaultdict(list)
    for trade in trades:
        grouped[str(key_function(trade) or "UNSPECIFIED")].append(trade)
    return {name: _trade_stats(grouped[name]) for name in sorted(grouped)}


def _percentile(values: Sequence[float], percentile: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    index = max(0, min(len(ordered) - 1, math.ceil(percentile * len(ordered)) - 1))
    return round(ordered[index], 6)


def _excursion_summary(rows: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    mae = [float(row["mae_price"]) for row in rows if row.get("mae_price") is not None]
    mfe = [float(row["mfe_price"]) for row in rows if row.get("mfe_price") is not None]
    return {
        "trades_with_measurement": len(mae),
        "trades_without_measurement": len(rows) - len(mae),
        "mae_price": {
            "average": round(sum(mae) / len(mae), 6) if mae else None,
            "median": round(float(median(mae)), 6) if mae else None,
            "p90": _percentile(mae, 0.90),
            "maximum": round(max(mae), 6) if mae else None,
        },
        "mfe_price": {
            "average": round(sum(mfe) / len(mfe), 6) if mfe else None,
            "median": round(float(median(mfe)), 6) if mfe else None,
            "p90": _percentile(mfe, 0.90),
            "maximum": round(max(mfe), 6) if mfe else None,
        },
    }


def _nominal_wall_clock_slots(entry: datetime, exit_time: datetime) -> int:
    """15-minute wall-clock slots fully inside ``(entry, exit_time]``.

    The slots are taken from the UTC 15-minute grid that the eligible-candle rule
    already uses: a slot starting at ``t`` counts when ``t > entry`` and
    ``t + 15m <= exit_time``. These are **nominal wall-clock slots**, not expected
    tradable candles: a slot inside a market closure is counted here as an
    unobserved slot, which is exactly why the count is never reported as a number
    of missing candles.
    """
    if exit_time <= entry:
        return 0
    epoch = datetime(1970, 1, 1)
    seconds = int((entry - epoch).total_seconds())
    remainder = seconds % 900
    if remainder:
        start = entry + timedelta(seconds=900 - remainder)
    else:
        start = entry + BAR_INTERVAL
    if start + BAR_INTERVAL > exit_time:
        return 0
    return int((exit_time - start).total_seconds() // 900)


def _temporal_coverage_status(eligible_bars: int, internal_non_m15_intervals: int) -> str:
    """Observed temporal coverage of one trade lifetime, from eligible candles only."""
    if eligible_bars <= 0:
        return TEMPORAL_COVERAGE_NO_BARS
    if eligible_bars == 1:
        return TEMPORAL_COVERAGE_SINGLE_BAR
    if internal_non_m15_intervals > 0:
        return TEMPORAL_COVERAGE_OBSERVED_GAPS
    return TEMPORAL_COVERAGE_OBSERVED_CONTINUOUS


def _attach_coverage(
    rows: Sequence[dict[str, Any]],
    coverage_state: Mapping[int, Mapping[str, Any]],
    trades: Sequence[ClosedTrade],
) -> None:
    """Attach per-trade observed-coverage diagnostics to the published rows.

    Coverage is derived from the *eligible* candles that were actually used, so a
    row whose measurement was withheld reports no eligible bar rather than a
    continuity claim about values that are no longer published.
    """
    for index, row in enumerate(rows):
        state = coverage_state.get(index) or {}
        eligible = int(row.get("complete_m15_bars", 0) or 0)
        entry = _utc_naive(trades[index].entry_time)
        exit_time = _utc_naive(trades[index].exit_time)
        nominal = _nominal_wall_clock_slots(entry, exit_time)
        non_m15 = int(state.get("eligible_non_m15_intervals", 0) or 0)
        row["eligible_m15_bars"] = eligible
        row["eligible_adjacent_m15_pairs"] = int(
            state.get("eligible_adjacent_m15_pairs", 0) or 0
        )
        row["eligible_non_m15_intervals"] = non_m15
        row["largest_internal_interval_minutes"] = int(
            state.get("largest_internal_interval_minutes", 0) or 0
        )
        row["nominal_wall_clock_slots"] = nominal
        row["unobserved_nominal_slots"] = max(0, nominal - eligible)
        row["temporal_coverage_status"] = _temporal_coverage_status(eligible, non_m15)
        row["expected_market_coverage"] = EXPECTED_MARKET_COVERAGE_UNKNOWN


def _temporal_coverage_summary(rows: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Aggregate observed coverage across trades, never claiming market availability."""
    measured = [row for row in rows if row.get("mae_price") is not None]
    by_status: Counter[str] = Counter(
        str(row.get("temporal_coverage_status") or "") for row in rows
    )
    with_gaps = [
        row
        for row in measured
        if row.get("temporal_coverage_status") == TEMPORAL_COVERAGE_OBSERVED_GAPS
    ]
    continuous = [
        row
        for row in measured
        if row.get("temporal_coverage_status") == TEMPORAL_COVERAGE_OBSERVED_CONTINUOUS
    ]
    single = [
        row
        for row in measured
        if row.get("temporal_coverage_status") == TEMPORAL_COVERAGE_SINGLE_BAR
    ]
    if with_gaps:
        status = COVERAGE_INCOMPLETE
    elif single:
        # A one-candle measurement has no observable interval, so its continuity
        # is unknown rather than complete.
        status = COVERAGE_UNKNOWN
    else:
        status = COVERAGE_COMPLETE
    return {
        "status": status,
        "trades_total": len(rows),
        "trades_measured": len(measured),
        "trades_unmeasured": len(rows) - len(measured),
        "trades_observed_continuous": len(continuous),
        "trades_with_observed_internal_gap": len(with_gaps),
        "trades_single_eligible_bar": len(single),
        "trades_no_eligible_bars": by_status.get(TEMPORAL_COVERAGE_NO_BARS, 0),
        "largest_observed_internal_interval_minutes": max(
            (int(row.get("largest_internal_interval_minutes", 0) or 0) for row in measured),
            default=0,
        ),
        "trades_with_unobserved_nominal_slots": sum(
            1 for row in rows if int(row.get("unobserved_nominal_slots", 0) or 0) > 0
        ),
        "applies_to": (
            "measured trades only; the aggregate status is vacuous when no trade was "
            "measured (see trades_measured)"
        ),
        "expected_market_coverage": EXPECTED_MARKET_COVERAGE_UNKNOWN,
        "expected_market_coverage_basis": _EXPECTED_COVERAGE_BASIS,
        "nominal_slot_definition": (
            "15-minute wall-clock slots fully inside the trade lifetime on the UTC "
            "quarter-hour grid; nominal slots, not expected tradable candles, so a slot "
            "inside a market closure is counted as unobserved rather than missing"
        ),
        "per_trade_status_counts": dict(sorted(by_status.items())),
    }


def _candidate_kind(event: Mapping[str, Any]) -> str:
    payload = event.get("payload") if isinstance(event.get("payload"), Mapping) else {}
    candidate = payload.get("candidate") if isinstance(payload.get("candidate"), Mapping) else {}
    return str(candidate.get("kind") or "UNSPECIFIED")


class AdvancedTradeAnalysisSystem:
    """Build a descriptive, read-only analysis from trades and the Event Ledger."""

    def __init__(self, display_timezone: str = "Asia/Tehran") -> None:
        if not isinstance(display_timezone, str) or not display_timezone.strip():
            raise ValueError("display_timezone must be a non-empty IANA timezone name")
        try:
            self._display_zone = ZoneInfo(display_timezone)
        except ZoneInfoNotFoundError as exc:
            raise ValueError(f"unknown display timezone: {display_timezone}") from exc
        self.display_timezone = display_timezone

    def analyze(
        self,
        trades: Sequence[ClosedTrade],
        event_records: Sequence[Mapping[str, Any]],
        *,
        run_id: str | None = None,
        run_status: str | None = None,
        event_ledger_integrity: Mapping[str, Any] | None = None,
        execution_data_path: str | Path | None = None,
        expected_execution_sha256: str | None = None,
    ) -> dict[str, Any]:
        trade_list = tuple(trades)
        events = tuple(dict(record) for record in event_records)
        candidate_events = [e for e in events if e.get("event_type") == "CANDIDATE_EVALUATED"]
        decision_events = [e for e in events if e.get("event_type") == "STRATEGY_DECISION_CREATED"]
        intent_events = [e for e in events if e.get("event_type") == "ORDER_INTENT_CREATED"]
        not_placed_events = [e for e in events if e.get("event_type") == "ORDER_INTENT_NOT_PLACED"]
        placed_events = [e for e in events if e.get("event_type") == "ORDER_PLACED"]
        rejected_order_events = [e for e in events if e.get("event_type") == "ORDER_REJECTED"]
        filled_events = [e for e in events if e.get("event_type") == "ORDER_FILLED"]
        cancelled_events = [e for e in events if e.get("event_type") == "ORDER_CANCELLED"]
        cancel_failed_events = [e for e in events if e.get("event_type") == "ORDER_CANCEL_FAILED"]
        closed_events = [e for e in events if e.get("event_type") == "TRADE_CLOSED"]

        kind_counts: dict[str, Counter[str]] = defaultdict(Counter)
        rule_validity_counts: Counter[str] = Counter()
        rule_validity_by_eligibility: dict[str, Counter[str]] = defaultdict(Counter)
        rule_rejection_counts: Counter[str] = Counter()
        blockers: Counter[str] = Counter()
        causes: Counter[str] = Counter()
        rejected_candidate_ids: set[str] = set()
        rejected_candidates_without_reason = 0
        decision_blocked_reasons: Counter[str] = Counter()
        missing_settings: Counter[str] = Counter()
        intent_not_placed_reasons: Counter[str] = Counter()
        order_rejection_reasons: Counter[str] = Counter()
        candidate_ids_with_intent = {str(e.get("candidate_id")) for e in intent_events if e.get("candidate_id")}
        candidate_ids_not_placed = {str(e.get("candidate_id")) for e in not_placed_events if e.get("candidate_id")}
        for event in decision_events:
            payload = event.get("payload") if isinstance(event.get("payload"), Mapping) else {}
            for reason in payload.get("blocked_reasons") or ():
                decision_blocked_reasons[str(reason)] += 1
            for setting in payload.get("missing_settings") or ():
                missing_settings[str(setting)] += 1

        for event in candidate_events:
            payload = event.get("payload") if isinstance(event.get("payload"), Mapping) else {}
            kind = _candidate_kind(event)
            eligible = bool(payload.get("eligible"))
            status = "eligible" if eligible else "rejected"
            kind_counts[kind][status] += 1
            kind_counts[kind]["total"] += 1
            rule = payload.get("rule_reason")
            rule_code = str(rule) if rule else None
            if rule_code:
                # ``rule_reason`` is the rule's own code. A ``VALID_*`` code states
                # that the candidate was legal and is never a rejection cause, even
                # when the candidate is later blocked; every other code is the
                # rule's own rejection reason.
                if rule_code.upper().startswith(VALIDITY_CODE_PREFIX):
                    rule_validity_counts[rule_code] += 1
                    rule_validity_by_eligibility[rule_code][status] += 1
                else:
                    rule_rejection_counts[rule_code] += 1
            if not eligible:
                rejected_candidate_ids.add(
                    str(event.get("candidate_id") or f"anonymous-{len(rejected_candidate_ids)}")
                )
                candidate_blockers = [
                    str(blocker) for blocker in (payload.get("blockers") or ())
                ]
                for blocker in dict.fromkeys(candidate_blockers):
                    blockers[blocker] += 1
                candidate_causes = list(dict.fromkeys(candidate_blockers))
                if (
                    rule_code
                    and not rule_code.upper().startswith(VALIDITY_CODE_PREFIX)
                    and rule_code not in candidate_causes
                ):
                    candidate_causes.append(rule_code)
                if candidate_causes:
                    for cause in candidate_causes:
                        causes[cause] += 1
                else:
                    # Never silently drop an unexplained rejection.
                    rejected_candidates_without_reason += 1

        for event in not_placed_events:
            payload = event.get("payload") if isinstance(event.get("payload"), Mapping) else {}
            reason = payload.get("reason")
            if reason:
                intent_not_placed_reasons[str(reason)] += 1
        for event in rejected_order_events:
            payload = event.get("payload") if isinstance(event.get("payload"), Mapping) else {}
            reason = payload.get("reason")
            if reason:
                order_rejection_reasons[str(reason)] += 1

        candidates_total = len(candidate_events)
        candidates_eligible = sum(1 for e in candidate_events if bool((e.get("payload") or {}).get("eligible")))
        candidates_rejected = candidates_total - candidates_eligible
        eligible_with_intent = sum(
            1 for e in candidate_events
            if bool((e.get("payload") or {}).get("eligible")) and str(e.get("candidate_id")) in candidate_ids_with_intent
        )
        eligible_without_intent = sum(
            1 for e in candidate_events
            if bool((e.get("payload") or {}).get("eligible")) and str(e.get("candidate_id")) not in candidate_ids_with_intent
        )

        funnel = {
            "decisions": len(decision_events),
            "candidates": {
                "total": candidates_total,
                "eligible": candidates_eligible,
                "rejected": candidates_rejected,
                "eligible_rate": round(candidates_eligible / candidates_total, 6) if candidates_total else None,
                "eligible_with_order_intent": eligible_with_intent,
                "eligible_without_order_intent": eligible_without_intent,
                "with_intent_not_placed": len(candidate_ids_not_placed),
            },
            "candidate_by_kind": {
                name: dict(sorted(counts.items())) for name, counts in sorted(kind_counts.items())
            },
            "orders": {
                "intents_created": len(intent_events),
                "intents_not_placed": len(not_placed_events),
                "placed": len(placed_events),
                "rejected": len(rejected_order_events),
                "filled": len(filled_events),
                "cancelled": len(cancelled_events),
                "cancel_failed": len(cancel_failed_events),
                "closed_trades": len(closed_events),
                "fill_rate_of_placed": round(len(filled_events) / len(placed_events), 6) if placed_events else None,
                "closed_rate_of_fills": round(len(closed_events) / len(filled_events), 6) if filled_events else None,
            },
        }

        decision_payload_candidates = sum(
            int((event.get("payload") or {}).get("candidate_count", 0) or 0)
            for event in decision_events
        )
        rejection_analysis = {
            # Rule validity codes describe *why a candidate was legal*, so they
            # are reported separately from rejection causes and never mix into
            # the blocker counters.
            "rule_validity_counts": dict(sorted(rule_validity_counts.items())),
            "rule_validity_by_eligibility": {
                name: dict(sorted(counts.items()))
                for name, counts in sorted(rule_validity_by_eligibility.items())
            },
            # Rule codes that themselves reject the candidate (not VALID_*).
            "rule_rejection_counts": dict(sorted(rule_rejection_counts.items())),
            "rejections": {
                "rejected_candidates": candidates_rejected,
                "classified_candidates": candidates_rejected - rejected_candidates_without_reason,
                "unclassified_candidates": rejected_candidates_without_reason,
                "cause_occurrence_total": sum(causes.values()),
                "cause_counts": dict(sorted(causes.items())),
                "definitions": {
                    "rule_validity_counts": (
                        "validity codes (VALID_*) across every candidate evaluation; the "
                        "denominator is all candidates, eligible or not, and these are "
                        "never rejection causes"
                    ),
                    "cause_counts": (
                        "rejected candidates naming each cause, where a cause is a recorded "
                        "blocker or a non-VALID_* rule code; a candidate with two causes "
                        "contributes one to each, so the sum may exceed rejected_candidates"
                    ),
                    "cause_occurrence_total": (
                        "sum of cause_counts; equal to classified_candidates when every "
                        "classified rejection has exactly one cause"
                    ),
                    "unclassified_candidates": (
                        "rejected candidates that recorded neither a blocker nor a "
                        "non-VALID_* rule code"
                    ),
                },
            },
            "blocker_counts": dict(sorted(blockers.items())),
            "decision_blocked_reason_counts": dict(sorted(decision_blocked_reasons.items())),
            "missing_setting_counts": dict(sorted(missing_settings.items())),
            "order_intent_not_placed_reason_counts": dict(sorted(intent_not_placed_reasons.items())),
            "order_rejection_reason_counts": dict(sorted(order_rejection_reasons.items())),
            "candidate_ids_not_placed": sorted(candidate_ids_not_placed),
            "decision_candidate_reconciliation": {
                "decision_payload_candidate_total": decision_payload_candidates,
                "candidate_evaluation_event_total": candidates_total,
                "matches": decision_payload_candidates == candidates_total,
            },
        }

        trade_by_order = {trade.order_id: trade for trade in trade_list}
        event_index: dict[str, dict[str, list[Mapping[str, Any]]]] = defaultdict(lambda: defaultdict(list))
        for event in events:
            order_id = event.get("order_id")
            if order_id:
                event_index[str(order_id)][str(event.get("event_type"))].append(event)
        candidate_by_id = {
            str(event.get("candidate_id")): event
            for event in candidate_events if event.get("candidate_id")
        }
        decision_by_id = {
            str(event.get("decision_id")): event
            for event in decision_events if event.get("decision_id")
        }

        lineage_rows: list[dict[str, Any]] = []
        complete_lineage = 0
        stage_names = ("decision", "candidate", "order_intent", "order_placed", "fill", "trade_closed")
        for trade in trade_list:
            related = event_index.get(str(trade.order_id), {})
            closed = related.get("TRADE_CLOSED", [])
            closed_event = closed[-1] if closed else None
            candidate_id = str(closed_event.get("candidate_id")) if closed_event and closed_event.get("candidate_id") else None
            decision_id = str(closed_event.get("decision_id")) if closed_event and closed_event.get("decision_id") else None
            candidate_event = candidate_by_id.get(candidate_id or "")
            decision_event = decision_by_id.get(decision_id or "")
            order_intent = related.get("ORDER_INTENT_CREATED", [])
            order_placed = related.get("ORDER_PLACED", [])
            fill = related.get("ORDER_FILLED", [])
            stages = {
                "decision": decision_event is not None,
                "candidate": candidate_event is not None,
                "order_intent": bool(order_intent),
                "order_placed": bool(order_placed),
                "fill": bool(fill),
                "trade_closed": closed_event is not None,
            }
            missing = [name for name in stage_names if not stages[name]]
            complete = not missing
            if complete:
                complete_lineage += 1
            lineage_rows.append({
                "order_id": trade.order_id,
                "trade_id": str(closed_event.get("trade_id")) if closed_event else None,
                "candidate_id": candidate_id,
                "decision_id": decision_id,
                "monthly_line_id": trade.monthly_level_id,
                "weekly_line_id": trade.weekly_level_id,
                "line_ids": list(closed_event.get("line_ids") or ()) if closed_event else [],
                "line_snapshot_ids": dict(closed_event.get("line_snapshot_ids") or {}) if closed_event else {},
                "complete": complete,
                "missing_stages": missing,
            })

        lineage = {
            "closed_trades": len(trade_list),
            "fully_traceable": complete_lineage,
            "partially_traceable": len(trade_list) - complete_lineage,
            "coverage_rate": round(complete_lineage / len(trade_list), 6) if trade_list else None,
            "required_stages": list(stage_names),
            "trades": lineage_rows,
        }

        # Authoritative line_id -> timeframe map, read from the ledger's own
        # published line snapshots (payload.lines[].timeframe). This is real
        # source metadata, not an inference from an identifier pattern.
        line_timeframes: dict[str, set[str]] = defaultdict(set)
        for event in events:
            if str(event.get("event_type") or "").upper() != "NUMERIC_LINE_SNAPSHOT_PUBLISHED":
                continue
            snapshot_payload = (
                event.get("payload") if isinstance(event.get("payload"), Mapping) else {}
            )
            for line in snapshot_payload.get("lines") or ():
                if not isinstance(line, Mapping):
                    continue
                published_id = line.get("line_id")
                timeframe = str(line.get("timeframe") or "").strip().upper()
                if isinstance(published_id, str) and published_id and timeframe in {
                    "MONTHLY", "WEEKLY"
                }:
                    line_timeframes[published_id].add(timeframe)

        # Join candidate exposure and realized results by timeframe-specific
        # stable line ID. A Confluence candidate references one Monthly AND one
        # Weekly line; counting the combined line_ids list in both tables would
        # incorrectly attribute each candidate to the opposite timeframe.
        monthly_candidate_line_stats: dict[str, Counter[str]] = defaultdict(Counter)
        weekly_candidate_line_stats: dict[str, Counter[str]] = defaultdict(Counter)
        attribution_counts: Counter[str] = Counter()
        unattributed_legacy: list[dict[str, Any]] = []
        for event in candidate_events:
            payload = event.get("payload") if isinstance(event.get("payload"), Mapping) else {}
            candidate = payload.get("candidate") if isinstance(payload.get("candidate"), Mapping) else {}
            eligible = bool(payload.get("eligible"))
            monthly_id = candidate.get("monthly")
            weekly_id = candidate.get("weekly")
            if monthly_id is not None or weekly_id is not None:
                attribution_counts["modern_candidate_fields"] += 1
            else:
                # Legacy payload written before candidate.monthly/weekly existed:
                # only the event-level line_ids remain. Attribute each identifier
                # strictly from published line-snapshot metadata.
                line_ids = [str(value) for value in (event.get("line_ids") or ())]
                resolved: dict[str, str] = {}
                unresolved: list[str] = []
                for line_id in line_ids:
                    timeframes = line_timeframes.get(line_id, set())
                    if len(timeframes) == 1:
                        side = "monthly" if "MONTHLY" in timeframes else "weekly"
                        if side in resolved:
                            unresolved.append(line_id)
                        else:
                            resolved[side] = line_id
                    else:
                        # Unknown or ambiguous timeframe: never guessed.
                        unresolved.append(line_id)
                kind = str(candidate.get("kind") or "")
                if (
                    not resolved
                    and len(line_ids) == 1
                    and kind in {"STANDALONE_MONTHLY", "STANDALONE_WEEKLY"}
                ):
                    # The candidate kind itself states this single line's timeframe.
                    resolved["monthly" if kind == "STANDALONE_MONTHLY" else "weekly"] = line_ids[0]
                    unresolved = []
                    attribution_counts["kind_fallback"] += 1
                elif resolved:
                    attribution_counts["legacy_line_ids"] += 1
                monthly_id = resolved.get("monthly")
                weekly_id = resolved.get("weekly")
                if unresolved or (monthly_id is None and weekly_id is None):
                    attribution_counts["unattributed"] += 1
                    unattributed_legacy.append(
                        {
                            "candidate_id": event.get("candidate_id"),
                            "decision_id": event.get("decision_id"),
                            "kind": kind or None,
                            "line_ids": line_ids,
                            "unresolved_line_ids": unresolved,
                            "reason": (
                                "no candidate.monthly/candidate.weekly field and no "
                                "published line snapshot maps these line_ids to exactly "
                                "one timeframe"
                                if unresolved
                                else "no candidate.monthly/candidate.weekly field and no line_ids"
                            ),
                        }
                    )
            if monthly_id is not None:
                stats = monthly_candidate_line_stats[str(monthly_id)]
                stats["candidates"] += 1
                stats["eligible"] += int(eligible)
                stats["rejected"] += int(not eligible)
            if weekly_id is not None:
                stats = weekly_candidate_line_stats[str(weekly_id)]
                stats["candidates"] += 1
                stats["eligible"] += int(eligible)
                stats["rejected"] += int(not eligible)
        monthly_line_trades: dict[str, list[ClosedTrade]] = defaultdict(list)
        weekly_line_trades: dict[str, list[ClosedTrade]] = defaultdict(list)
        for trade in trade_list:
            if trade.monthly_level_id:
                monthly_line_trades[str(trade.monthly_level_id)].append(trade)
            if trade.weekly_level_id:
                weekly_line_trades[str(trade.weekly_level_id)].append(trade)

        def build_line_rows(
            candidate_stats: Mapping[str, Counter[str]],
            trade_stats: Mapping[str, Sequence[ClosedTrade]],
        ) -> dict[str, dict[str, Any]]:
            line_ids = sorted(set(candidate_stats) | set(trade_stats))
            output: dict[str, dict[str, Any]] = {}
            for line_id in line_ids:
                candidate = candidate_stats.get(line_id, Counter())
                closed = list(trade_stats.get(line_id, ()))
                output[line_id] = {
                    "candidate_count": int(candidate.get("candidates", 0)),
                    "eligible_candidates": int(candidate.get("eligible", 0)),
                    "rejected_candidates": int(candidate.get("rejected", 0)),
                    "closed_trade_performance": _trade_stats(closed),
                }
            return output

        try:
            excursions, excursion_meta = self._calculate_excursions(
                trade_list,
                execution_data_path=execution_data_path,
                expected_sha256=expected_execution_sha256,
            )
        except Exception as exc:  # analysis failure must not alter trade execution outcome
            excursions = []
            excursion_meta = {
                "status": "ANALYSIS_ERROR",
                "reason_code": "UNEXPECTED_ANALYSIS_ERROR",
                "reason": f"{type(exc).__name__}: {exc}",
                "method": "M15_OHLC_FULL_CANDLES_ONLY",
                "source_path": str(execution_data_path) if execution_data_path else None,
            }
        excursion_meta = dict(excursion_meta)
        outcome, verification_reason = _verification_semantics(excursion_meta)
        excursion_meta["verification_outcome"] = outcome
        excursion_meta["verification_reason_code"] = verification_reason
        # One message source for JSON, CLI and Web UI, so the three layers cannot
        # describe the same analysis differently.
        excursion_meta["verification_warnings"] = _verification_warnings(
            excursion_meta, outcome
        )
        by_order_excursion = {str(item["order_id"]): item for item in excursions}
        grouped_excursions: dict[str, list[Mapping[str, Any]]] = defaultdict(list)
        grouped_side: dict[str, list[Mapping[str, Any]]] = defaultdict(list)
        enriched_trades: list[dict[str, Any]] = []
        for trade in trade_list:
            excursion = by_order_excursion.get(str(trade.order_id))
            row = {
                "order_id": trade.order_id,
                "side": trade.side,
                "setup_kind": trade.kind,
                "monthly_line_id": trade.monthly_level_id,
                "weekly_line_id": trade.weekly_level_id,
                "net_pnl": round(float(trade.net_pnl), 6),
                "exit_reason": trade.exit_reason,
                "mae_price": excursion.get("mae_price") if excursion else None,
                "mfe_price": excursion.get("mfe_price") if excursion else None,
                "complete_m15_bars": excursion.get("complete_m15_bars", 0) if excursion else 0,
                "excursion_status": excursion.get("status", "NOT_CALCULATED") if excursion else "NOT_CALCULATED",
                "eligible_m15_bars": (
                    excursion.get("eligible_m15_bars") if excursion else None
                ),
                "eligible_adjacent_m15_pairs": (
                    excursion.get("eligible_adjacent_m15_pairs") if excursion else None
                ),
                "eligible_non_m15_intervals": (
                    excursion.get("eligible_non_m15_intervals") if excursion else None
                ),
                "largest_internal_interval_minutes": (
                    excursion.get("largest_internal_interval_minutes") if excursion else None
                ),
                "temporal_coverage_status": (
                    excursion.get("temporal_coverage_status") if excursion else None
                ),
                "nominal_wall_clock_slots": (
                    excursion.get("nominal_wall_clock_slots") if excursion else None
                ),
                "unobserved_nominal_slots": (
                    excursion.get("unobserved_nominal_slots") if excursion else None
                ),
                "expected_market_coverage": (
                    excursion.get("expected_market_coverage") if excursion else None
                ),
            }
            enriched_trades.append(row)
            if row["mae_price"] is not None:
                grouped_excursions[trade.kind].append(row)
                grouped_side[trade.side].append(row)

        def exit_hour(trade: ClosedTrade) -> str:
            moment = _utc_naive(trade.exit_time).replace(tzinfo=timezone.utc).astimezone(self._display_zone)
            return moment.strftime("%H")

        def exit_weekday(trade: ClosedTrade) -> str:
            moment = _utc_naive(trade.exit_time).replace(tzinfo=timezone.utc).astimezone(self._display_zone)
            return moment.strftime("%A")

        trade_quality = {
            "ambiguous_trades": sum(bool(trade.ambiguous) for trade in trade_list),
            "entry_candle_exit_trades": sum(bool(trade.entry_candle_exit) for trade in trade_list),
            "missing_reference_price": sum(trade.reference_price is None for trade in trade_list),
            "missing_cycle_id": sum(trade.cycle_id is None for trade in trade_list),
            "trades_with_nonzero_costs": sum(float(trade.costs) != 0.0 for trade in trade_list),
        }
        event_type_counts = Counter(str(event.get("event_type", "UNKNOWN")) for event in events)
        return {
            "schema_version": ANALYSIS_SCHEMA_VERSION,
            "analysis_version": "advanced_trade_analysis_v1",
            "run_id": run_id,
            "run_status": run_status,
            "display_timezone": self.display_timezone,
            "generated_at_utc": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
            "scope": "read-only post-execution analysis of closed trades, Event Ledger and M15 OHLC",
            "strategy_feedback_enabled": False,
            "trade_summary": _trade_stats(trade_list),
            "trade_quality": trade_quality,
            "trade_breakdown": {
                "by_side": _grouped_trade_stats(trade_list, lambda trade: trade.side),
                "by_setup_kind": _grouped_trade_stats(trade_list, lambda trade: trade.kind),
                "by_exit_reason": _grouped_trade_stats(trade_list, lambda trade: trade.exit_reason),
                "by_monthly_line": _grouped_trade_stats(trade_list, lambda trade: trade.monthly_level_id),
                "by_weekly_line": _grouped_trade_stats(trade_list, lambda trade: trade.weekly_level_id),
                "by_exit_hour": _grouped_trade_stats(trade_list, exit_hour),
                "by_exit_weekday": _grouped_trade_stats(trade_list, exit_weekday),
            },
            "line_analysis": {
                "monthly": build_line_rows(monthly_candidate_line_stats, monthly_line_trades),
                "weekly": build_line_rows(weekly_candidate_line_stats, weekly_line_trades),
                "attribution": {
                    "method": (
                        "Candidate associations use the candidate's own monthly/weekly "
                        "level ID; legacy payloads without those fields fall back to the "
                        "ledger's published line-snapshot timeframe for each line_id, and "
                        "to the candidate kind only for a single-line STANDALONE candidate."
                    ),
                    "counts": dict(sorted(attribution_counts.items())),
                    "unattributed_candidates": len(unattributed_legacy),
                    "unattributed": unattributed_legacy[:500],
                    "unattributed_truncated": len(unattributed_legacy) > 500,
                },
                "note": (
                    "Candidate associations come from the candidate's monthly/weekly level "
                    "ID (legacy line_ids only when published line snapshots identify the "
                    "timeframe); realized results come from closed trades."
                ),
            },
            "decision_funnel": funnel,
            "rejection_analysis": rejection_analysis,
            "event_type_counts": dict(sorted(event_type_counts.items())),
            "trade_lineage": lineage,
            "excursion_analysis": {
                **excursion_meta,
                "overall": _excursion_summary(enriched_trades),
                "by_setup_kind": {
                    key: _excursion_summary(rows) for key, rows in sorted(grouped_excursions.items())
                },
                "by_side": {
                    key: _excursion_summary(rows) for key, rows in sorted(grouped_side.items())
                },
                "per_trade": enriched_trades,
            },
            "event_ledger_integrity": dict(
                event_ledger_integrity
                if event_ledger_integrity is not None
                else _derived_integrity(events)
            ),
            "limitations": [
                "MAE/MFE are price-distance estimates, not account-currency P/L.",
                (
                    "gross_profit is the summed net P&L of winning trades and gross_loss the "
                    "absolute summed net P&L of losing trades, so profit_factor = gross_profit / "
                    "gross_loss on one net basis; gross_pnl is the separate before-cost total."
                ),
                (
                    "MAE/MFE require Bid/Ask OHLC (BUY uses Bid, SELL uses Ask); a single-price "
                    "dataset is reported as SOURCE_LACKS_BID_ASK and left unmeasured rather than "
                    "approximated from generic OHLC."
                ),
                "Only complete M15 candles fully contained in the trade lifetime are included.",
                "Partial entry and exit candles are excluded because OHLC cannot identify intrabar position timing.",
                (
                    "A verified dataset hash proves file identity only, and a verified M15 "
                    "grid proves the observed candle cadence only; neither proves that every "
                    "tradable candle of a trade lifetime was observed."
                ),
                (
                    "Temporal coverage is judged from observed eligible candles. An interval "
                    "between two observed candles is evidence of an unobserved interval, not "
                    "proof of data loss, and no broker or session calendar is available to "
                    "classify it: expected market availability is reported as UNKNOWN."
                ),
                "M15 OHLC estimates cannot establish tick order, queue position, latency or real broker fills.",
            ],
        }

    def analyze_saved_run(
        self,
        run_directory: str | Path,
        *,
        execution_data_path: str | Path | None = None,
        expected_execution_sha256: str | None = None,
    ) -> dict[str, Any]:
        """Re-analyze an already completed/aborted Web UI run from immutable artifacts."""
        directory = Path(run_directory)
        report_path = directory / "report.json"
        event_path = directory / "events.jsonl"
        if not report_path.is_file():
            raise AdvancedAnalysisError(f"run report does not exist: {report_path}")
        try:
            report = json.loads(report_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise AdvancedAnalysisError(f"could not read run report {report_path}: {exc}") from exc
        if not isinstance(report, dict):
            raise AdvancedAnalysisError("run report must be a JSON object")

        raw_trades = report.get("trades")
        if not isinstance(raw_trades, list):
            partial = report.get("partial_result")
            raw_trades = partial.get("trades", []) if isinstance(partial, Mapping) else []
        trades = [self._closed_trade_from_dict(item) for item in raw_trades if isinstance(item, Mapping)]
        run_id = directory.name
        instrument = str(report.get("instrument") or "XAUUSD")
        events: list[dict[str, Any]] = []
        try:
            events, integrity = read_event_ledger(
                event_path, expected_run_id=run_id, expected_instrument=instrument
            )
        except AdvancedAnalysisError as exc:
            integrity = {
                "available": False,
                "valid": False,
                "integrity_status": LEDGER_STATUS_UNAVAILABLE,
                "lifecycle_complete": False,
                "path": str(event_path),
                "event_count": 0,
                "errors": [str(exc)],
            }
        integrity = dict(integrity)
        integrity.update(self._run_status_consistency(directory, integrity))

        data_sources = report.get("data_sources") if isinstance(report.get("data_sources"), Mapping) else {}
        execution_source = data_sources.get("execution") if isinstance(data_sources.get("execution"), Mapping) else {}
        selected_data_path = execution_data_path or execution_source.get("path")
        expected_hash = expected_execution_sha256 or execution_source.get("sha256")
        terminal = integrity.get("terminal_event")
        status = {
            "RUN_COMPLETED": "COMPLETED",
            "RUN_ABORTED": "ABORTED",
            "RUN_FAILED": "FAILED",
            "RUN_ABANDONED": "ABANDONED",
        }.get(str(terminal), "INCOMPLETE")
        return self.analyze(
            trades,
            events,
            run_id=run_id,
            run_status=status,
            event_ledger_integrity=integrity,
            execution_data_path=selected_data_path,
            expected_execution_sha256=str(expected_hash) if expected_hash else None,
        )

    @staticmethod
    def _run_status_consistency(
        directory: Path, integrity: Mapping[str, Any]
    ) -> dict[str, Any]:
        """Compare the ledger's terminal event with the run's stored metadata.

        The run metadata (``meta.json``) is written by the runner independently of
        the ledger, so disagreement means at least one artifact is not the run's
        true lifecycle. Also used by aborted (``ABORTED``) runs, which stay valid.
        """
        meta_path = directory / "meta.json"
        if not meta_path.is_file():
            return {"run_status_metadata": None, "run_status_matches_ledger": None}
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            return {"run_status_metadata": None, "run_status_matches_ledger": None}
        status = str((meta or {}).get("status") or "").strip().upper() or None
        expected_terminal = _TERMINAL_BY_RUN_STATUS.get(status or "")
        terminal = integrity.get("terminal_event")
        if expected_terminal is None or not integrity.get("available"):
            return {"run_status_metadata": status, "run_status_matches_ledger": None}
        matches = terminal == expected_terminal
        result: dict[str, Any] = {
            "run_status_metadata": status,
            "run_status_matches_ledger": matches,
        }
        if not matches and integrity.get("valid"):
            result.update(
                {
                    "valid": False,
                    "integrity_status": LEDGER_STATUS_RUN_STATUS_MISMATCH,
                    "lifecycle_complete": False,
                    "errors": [
                        *list(integrity.get("errors") or []),
                        f"ledger terminal event {terminal} does not match run metadata "
                        f"status {status}",
                    ],
                }
            )
        return result

    @staticmethod
    def _closed_trade_from_dict(item: Mapping[str, Any]) -> ClosedTrade:
        try:
            def optional_float(name: str) -> float | None:
                value = item.get(name)
                return None if value is None else float(value)
            return ClosedTrade(
                order_id=str(item["order_id"]),
                ticket=str(item.get("ticket") or ""),
                kind=str(item.get("kind") or "UNSPECIFIED"),
                candidate_key=str(item.get("candidate_key") or ""),
                side=str(item["side"]),
                lot_size=float(item["lot_size"]),
                entry_price=float(item["entry_price"]),
                stop_loss=float(item["stop_loss"]),
                take_profit=float(item["take_profit"]),
                entry_time=_utc_naive(str(item["entry_time"])),
                exit_time=_utc_naive(str(item["exit_time"])),
                exit_price=float(item["exit_price"]),
                exit_reason=str(item["exit_reason"]),
                gross_pnl=float(item["gross_pnl"]),
                costs=float(item.get("costs", 0.0)),
                net_pnl=float(item["net_pnl"]),
                spread_cost=float(item.get("spread_cost", 0.0)),
                commission=float(item.get("commission", 0.0)),
                slippage_cost=float(item.get("slippage_cost", 0.0)),
                swap_cost=float(item.get("swap_cost", 0.0)),
                ambiguous=bool(item.get("ambiguous", False)),
                reference_price=optional_float("reference_price"),
                cycle_id=str(item.get("cycle_id")) if item.get("cycle_id") is not None else None,
                monthly_level_id=str(item.get("monthly_level_id")) if item.get("monthly_level_id") is not None else None,
                weekly_level_id=str(item.get("weekly_level_id")) if item.get("weekly_level_id") is not None else None,
                entry_candle_exit=bool(item.get("entry_candle_exit", False)),
            )
        except (KeyError, TypeError, ValueError) as exc:
            raise AdvancedAnalysisError(f"invalid closed-trade record: {exc}") from exc

    def _calculate_excursions(
        self,
        trades: Sequence[ClosedTrade],
        *,
        execution_data_path: str | Path | None,
        expected_sha256: str | None,
    ) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        if not trades:
            return [], {
                "status": "NO_CLOSED_TRADES",
                "reason_code": "NO_CLOSED_TRADES",
                "method": "M15_OHLC_FULL_CANDLES_ONLY",
                "source_path": str(execution_data_path) if execution_data_path else None,
            }
        if execution_data_path is None:
            return [], {
                "status": "UNAVAILABLE",
                "reason_code": "EXECUTION_DATA_NOT_SUPPLIED",
                "reason": "execution data path was not supplied",
                "method": "M15_OHLC_FULL_CANDLES_ONLY",
                "source_path": None,
            }
        if expected_sha256 is None:
            return [], {
                "status": "SOURCE_HASH_NOT_IN_PROVENANCE",
                "reason_code": "PROVENANCE_HASH_MISSING",
                "reason": "the run does not record an execution dataset SHA-256; MAE/MFE were not calculated",
                "method": "M15_OHLC_FULL_CANDLES_ONLY",
                "source_path": str(execution_data_path),
                "source_hash_verified": False,
                "source_hash_match_status": "NOT_PROVIDED",
            }
        path = Path(execution_data_path)
        if not path.is_file():
            return [], {
                "status": "UNAVAILABLE",
                "reason_code": "EXECUTION_DATA_MISSING",
                "reason": "execution dataset file is missing",
                "method": "M15_OHLC_FULL_CANDLES_ONLY",
                "source_path": str(path),
                "expected_source_sha256": expected_sha256,
                "source_hash_verified": False,
                "source_hash_match_status": "SOURCE_MISSING",
            }
        source_hash = _sha256_file(path)
        hash_matches = expected_sha256 is not None and source_hash == expected_sha256
        if expected_sha256 is not None and not hash_matches:
            source_hash_after_check = _sha256_file(path)
            unchanged = source_hash_after_check == source_hash
            return [], {
                "status": "SOURCE_HASH_MISMATCH",
                "reason_code": "SOURCE_HASH_MISMATCH",
                "reason": "execution dataset SHA-256 differs from the run provenance; excursions were not calculated",
                "method": "M15_OHLC_FULL_CANDLES_ONLY",
                "source_path": str(path),
                "source_sha256": source_hash,
                "source_sha256_after": source_hash_after_check,
                "expected_source_sha256": expected_sha256,
                "source_hash_verified": False,
                "source_unchanged_during_analysis": unchanged,
                "source_hash_match_status": "MISMATCH" if unchanged else "SOURCE_CHANGED_DURING_ANALYSIS",
            }

        # The dataset must genuinely carry both quote sides before any excursion is
        # measured. A single-price file is reported as unsupported and left
        # unmeasured: substituting generic OHLC would silently give BUY trades an
        # Ask-based extreme and SELL trades a Bid-based one.
        price_source = _classify_price_source(path)
        if price_source["kind"] != PRICE_SOURCE_BID_ASK:
            unmeasured = [
                {
                    "order_id": trade.order_id,
                    "mae_price": None,
                    "mfe_price": None,
                    "complete_m15_bars": 0,
                    "status": EXCURSION_STATUS_SOURCE_LACKS_BID_ASK,
                }
                for trade in trades
            ]
            _attach_coverage(unmeasured, {}, trades)
            return unmeasured, {
                "status": EXCURSION_STATUS_SOURCE_LACKS_BID_ASK,
                "reason_code": EXCURSION_REASON_SOURCE_LACKS_BID_ASK,
                "reason": price_source.get("reason"),
                "method": "M15_OHLC_FULL_CANDLES_ONLY",
                "source_path": str(path),
                "source_sha256": source_hash,
                "expected_source_sha256": expected_sha256,
                "source_hash_verified": True,
                "source_unchanged_during_analysis": True,
                "source_hash_match_status": "MATCH",
                "price_source": price_source["kind"],
                "missing_price_columns": list(price_source.get("missing_columns") or ()),
                "missing_price_sides": list(price_source.get("missing_price_sides") or ()),
                "price_basis": "BUY requires Bid High/Low; SELL requires Ask High/Low",
                "complete_candles_only": True,
                "partial_entry_and_exit_candles_excluded": True,
                "price_unit": "XAUUSD quote-price units; not account-currency P/L and not pips",
            }

        indexed = sorted(enumerate(trades), key=lambda pair: (_utc_naive(pair[1].entry_time), pair[0]))
        per_trade: dict[int, dict[str, Any]] = {
            index: {
                "order_id": trade.order_id,
                "mae_price": 0.0,
                "mfe_price": 0.0,
                "complete_m15_bars": 0,
                "status": "NO_COMPLETE_M15_CANDLES",
            }
            for index, trade in enumerate(trades)
        }
        active: list[tuple[int, ClosedTrade]] = []
        cursor = 0
        bars_scanned = 0
        bid_ask_bars = 0
        single_price_bars = 0
        unsupported_bars = 0
        consecutive_m15_pairs = 0
        previous_bar_open: datetime | None = None
        # Observed grid diagnostics. ``intervals_*`` count *adjacent scanned
        # candle pairs*, so their sum is always ``bars_scanned - 1``.
        intervals_longer = 0
        intervals_shorter = 0
        off_grid_intervals = 0
        largest_interval_minutes = 0
        observed_gap_minutes: Counter[int] = Counter()
        # Per-trade eligible-candle bookkeeping, kept out of the published rows
        # until it is summarised below.
        coverage_state: dict[int, dict[str, Any]] = {
            index: {
                "last_eligible_bar_open": None,
                "eligible_adjacent_m15_pairs": 0,
                "eligible_non_m15_intervals": 0,
                "largest_internal_interval_minutes": 0,
            }
            for index in range(len(trades))
        }
        for event in CsvReplayFeed(path, instrument="XAUUSD").events():
            if not isinstance(event, CompletedCandleEvent):
                continue
            bar_open = event.open_time
            bar_close = event.close_time
            # The whole feed is scanned: the spacing verdict describes the observed
            # grid of the dataset, so truncating the scan at the last trade exit
            # would make it depend on how short the final trade happened to be.
            bars_scanned += 1
            if previous_bar_open is not None:
                delta = bar_open - previous_bar_open
                if delta == BAR_INTERVAL:
                    consecutive_m15_pairs += 1
                elif delta > BAR_INTERVAL:
                    intervals_longer += 1
                    minutes = int(delta.total_seconds() // 60)
                    largest_interval_minutes = max(largest_interval_minutes, minutes)
                    observed_gap_minutes[minutes] += 1
                else:
                    intervals_shorter += 1
                if delta.total_seconds() % 900:
                    off_grid_intervals += 1
            previous_bar_open = bar_open
            while cursor < len(indexed) and _utc_naive(indexed[cursor][1].entry_time) <= bar_open:
                active.append(indexed[cursor])
                cursor += 1
            candle = event.candle
            if not isinstance(candle, (BidAskCandle, Candle)):
                unsupported_bars += 1
                continue
            if isinstance(candle, BidAskCandle):
                bid_ask_bars += 1
            else:
                single_price_bars += 1
            for index, trade in active:
                entry = _utc_naive(trade.entry_time)
                exit_time = _utc_naive(trade.exit_time)
                # Use only candles fully inside the position lifetime. Entry
                # and exit timestamps in the OHLC engine are bar-open times;
                # therefore the entry bar itself must be excluded even when
                # bar_open == entry. The exit bar is excluded by requiring its
                # close to be no later than the exit timestamp.
                if bar_open <= entry or bar_close > exit_time:
                    continue
                if isinstance(candle, BidAskCandle):
                    if trade.side.upper() == "BUY":
                        favorable = candle.bid_high - trade.entry_price
                        adverse = trade.entry_price - candle.bid_low
                    else:
                        favorable = trade.entry_price - candle.ask_low
                        adverse = candle.ask_high - trade.entry_price
                else:
                    # A single-price candle has no Bid/Ask sides, so neither a BUY
                    # (Bid) nor a SELL (Ask) excursion can be measured from it.
                    continue
                current = per_trade[index]
                state = coverage_state[index]
                previous_open = state["last_eligible_bar_open"]
                if previous_open is not None:
                    delta = bar_open - previous_open
                    if delta == BAR_INTERVAL:
                        state["eligible_adjacent_m15_pairs"] += 1
                    else:
                        state["eligible_non_m15_intervals"] += 1
                        state["largest_internal_interval_minutes"] = max(
                            int(state["largest_internal_interval_minutes"]),
                            int(delta.total_seconds() // 60),
                        )
                state["last_eligible_bar_open"] = bar_open
                current["mfe_price"] = round(max(float(current["mfe_price"]), favorable, 0.0), 6)
                current["mae_price"] = round(max(float(current["mae_price"]), adverse, 0.0), 6)
                current["complete_m15_bars"] = int(current["complete_m15_bars"]) + 1
                current["status"] = "MEASURED"
            active = [
                (index, trade)
                for index, trade in active
                if _utc_naive(trade.exit_time) >= bar_close
            ]

        source_hash_after = _sha256_file(path)
        rows = [per_trade[index] for index in range(len(trades))]
        for row in rows:
            if int(row.get("complete_m15_bars", 0)) == 0:
                row["mae_price"] = None
                row["mfe_price"] = None
        if source_hash_after != source_hash:
            for row in rows:
                row["mae_price"] = None
                row["mfe_price"] = None
                row["complete_m15_bars"] = 0
                row["status"] = "SOURCE_CHANGED_DURING_ANALYSIS"
            _attach_coverage(rows, coverage_state, trades)
            return rows, {
                "status": "SOURCE_CHANGED_DURING_ANALYSIS",
                "reason": "execution dataset changed while MAE/MFE was being calculated",
                "method": "M15_OHLC_FULL_CANDLES_ONLY",
                "source_path": str(path),
                "source_sha256_before": source_hash,
                "source_sha256_after": source_hash_after,
                "source_hash_verified": False,
                "source_unchanged_during_analysis": False,
                "source_hash_match_status": "SOURCE_CHANGED_DURING_ANALYSIS",
            }
        # Spacing verification requires an *observable* M15 grid: at least one
        # adjacent 15-minute pair, no shorter interval and no off-grid step. Long
        # intervals do not invalidate the grid -- they are counted and reported as
        # observed intervals instead of being called missing candles.
        if bars_scanned < 2:
            spacing_status = M15_SPACING_INSUFFICIENT
        elif consecutive_m15_pairs > 0 and intervals_shorter == 0 and off_grid_intervals == 0:
            spacing_status = M15_SPACING_VERIFIED
        else:
            spacing_status = M15_SPACING_UNVERIFIED
        if consecutive_m15_pairs == 0:
            for row in rows:
                if int(row.get("complete_m15_bars", 0)) == 0:
                    # No complete candle was available inside this trade. Keep
                    # that fact distinct from a measured row whose feed cadence
                    # could not be verified.
                    row["status"] = "NO_COMPLETE_M15_CANDLES"
                    continue
                row["mae_price"] = None
                row["mfe_price"] = None
                row["complete_m15_bars"] = 0
                row["status"] = spacing_status
        if bid_ask_bars == 0 and single_price_bars > 0:
            # Defensive: the header gate above normally prevents this. No Bid/Ask
            # candle was ever seen, so nothing may be reported as measured.
            for row in rows:
                row["mae_price"] = None
                row["mfe_price"] = None
                row["complete_m15_bars"] = 0
                row["status"] = EXCURSION_STATUS_SOURCE_LACKS_BID_ASK
            _attach_coverage(rows, coverage_state, trades)
            return rows, {
                "status": EXCURSION_STATUS_SOURCE_LACKS_BID_ASK,
                "reason_code": EXCURSION_REASON_SOURCE_LACKS_BID_ASK,
                "reason": (
                    "the execution dataset produced no Bid/Ask candles, so BUY (Bid) and "
                    "SELL (Ask) excursions cannot be measured"
                ),
                "method": "M15_OHLC_FULL_CANDLES_ONLY",
                "source_path": str(path),
                "source_sha256": source_hash,
                "expected_source_sha256": expected_sha256,
                "source_hash_verified": bool(source_hash_after == source_hash),
                "source_unchanged_during_analysis": source_hash_after == source_hash,
                "source_hash_match_status": "MATCH",
                "price_source": price_source["kind"],
                "missing_price_sides": ["BID", "ASK"],
                "bars_scanned_through_last_trade": bars_scanned,
                "single_price_bars_seen": single_price_bars,
                "complete_candles_only": True,
                "partial_entry_and_exit_candles_excluded": True,
                "price_unit": "XAUUSD quote-price units; not account-currency P/L and not pips",
            }
        _attach_coverage(rows, coverage_state, trades)
        coverage_summary = _temporal_coverage_summary(rows)
        return rows, {
            "status": "COMPLETED" if (bid_ask_bars or single_price_bars) and consecutive_m15_pairs else spacing_status,
            "reason_code": "MEASURED",
            "m15_spacing_status": spacing_status,
            # The spacing block states *what was observed*. Its definition is
            # deliberately stronger than "one adjacent pair exists": the grid must
            # advance by 15 minutes with no shorter or off-grid step. Intervals
            # longer than 15 minutes are counted here, never called missing candles.
            "m15_spacing": {
                "status": spacing_status,
                "definition": (
                    "VERIFIED_M15_SPACING requires at least two observed candles, at "
                    "least one adjacent 15-minute pair, no interval shorter than 15 "
                    "minutes and no off-grid step; it describes the observed candle "
                    "grid only and is neither sufficient for, nor a claim of, complete "
                    "temporal coverage"
                ),
                "bars_scanned": bars_scanned,
                "bars_scanned_through_last_trade": bars_scanned,  # deprecated alias
                "intervals_observed": max(0, bars_scanned - 1),
                "intervals_exactly_15_minutes": consecutive_m15_pairs,
                "intervals_longer_than_15_minutes": intervals_longer,
                "intervals_shorter_than_15_minutes": intervals_shorter,
                "off_grid_intervals": off_grid_intervals,
                "observed_gap_count": sum(observed_gap_minutes.values()),
                "largest_observed_interval_minutes": largest_interval_minutes,
                "observed_gap_minutes": {
                    str(minutes): count
                    for minutes, count in sorted(observed_gap_minutes.items())
                },
                "expected_market_availability": EXPECTED_MARKET_COVERAGE_UNKNOWN,
            },
            "temporal_coverage": coverage_summary,
            "method": "M15_OHLC_FULL_CANDLES_ONLY",
            "source_path": str(path),
            "source_sha256": source_hash,
            "source_sha256_after": source_hash_after,
            "expected_source_sha256": expected_sha256,
            "source_hash_verified": bool(expected_sha256 is not None and hash_matches and source_hash_after == source_hash),
            "source_unchanged_during_analysis": source_hash_after == source_hash,
            "source_hash_match_status": ("MATCH" if hash_matches else "NOT_PROVIDED"),
            "bars_scanned": bars_scanned,
            "bars_scanned_through_last_trade": bars_scanned,  # deprecated alias
            "consecutive_15m_pairs": consecutive_m15_pairs,
            "bid_ask_bars_seen": bid_ask_bars,
            "single_price_bars_seen": single_price_bars,
            "unsupported_bars": unsupported_bars,
            "price_basis": "BUY uses Bid High/Low; SELL uses Ask High/Low when Bid/Ask OHLC is available",
            "complete_candles_only": True,
            "partial_entry_and_exit_candles_excluded": True,
            "price_unit": "XAUUSD quote-price units; not account-currency P/L and not pips",
        }
