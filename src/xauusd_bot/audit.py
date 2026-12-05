"""Persistent audit for a replay stopped by a critical execution-safety failure.

Refresh failures, pending-order invalidation failures, and missed mandatory
session-flat windows stop replay before any further bar can be processed. The
ordinary report writer never runs, so this module persists the partial state and
structured failure details in a standalone ABORTED document.

The document states ``status: ABORTED`` and ``partial: true`` at the top level
and carries no metrics, so it can never be read as a completed backtest or as a
performance result. Writing is atomic (temporary file in the destination
directory, then ``os.replace``) and never overwrites an existing file: a name
collision gets a numeric suffix instead.

Nothing here touches trading logic; it only serialises what the replay already
recorded.
"""

from __future__ import annotations

import json
import os
import tempfile
from datetime import datetime
from pathlib import Path
from typing import Mapping

ABORTED_STATUS = "ABORTED"
AUDIT_SCHEMA = "refresh_cancel_failed/1"

_METRICS_NOTE = (
    "No metrics were computed: the replay stopped at the failed level refresh. "
    "The cycles, trades and equity below are an incomplete fragment and must "
    "never be treated as a performance result."
)


class RefreshAuditError(RuntimeError):
    """Writing (or serialising) the aborted-refresh audit failed.

    ``original`` keeps the structured replay exception, so a caller that catches
    this error can still report the trading failure itself instead of losing it.
    """

    def __init__(
        self,
        message: str,
        *,
        path: str | Path | None = None,
        original: BaseException | None = None,
    ) -> None:
        super().__init__(message)
        self.path = Path(path) if path is not None else None
        self.original = original


def refresh_failure_path(
    report_path: str | Path | None,
    *,
    suffix: str = ".refresh_failure",
    default: str = "reports/refresh_failure.json",
) -> Path:
    """Derive the aborted-report path from the requested (successful) path.

    ``reports/backtest.json`` becomes ``reports/backtest.refresh_failure.json``,
    so the successful report is never the write target.
    """
    if report_path is None:
        return Path(default)
    target = Path(report_path)
    extension = target.suffix or ".json"
    stem = target.name[: -len(target.suffix)] if target.suffix else target.name
    return target.with_name(f"{stem}{suffix}{extension}")


def build_refresh_failure_report(
    exc: BaseException,
    *,
    command: str | None = None,
) -> dict[str, object]:
    """Build the ABORTED document from a structured replay-safety exception."""
    details: dict[str, object] = dict(getattr(exc, "details", {}) or {})
    partial = getattr(exc, "partial", None)

    events = [dict(event) for event in (getattr(partial, "order_events", []) or [])]
    cycles = [dict(cycle) for cycle in (getattr(partial, "cycles", []) or [])]
    trades = list(getattr(partial, "trades", []) or [])
    equity_curve = [dict(point) for point in (getattr(partial, "equity_curve", []) or [])]
    warnings = list(getattr(partial, "warnings", ()) or ())
    missing_settings = list(getattr(partial, "missing_settings", ()) or ())

    def of_action(*names: str) -> list[dict[str, object]]:
        return [event for event in events if event.get("action") in names]

    refresh_orders = [dict(order) for order in (details.get("orders") or [])]
    order_ids = list(details.get("order_ids") or [])

    return {
        "schema": AUDIT_SCHEMA,
        "status": ABORTED_STATUS,
        "partial": True,
        "error": {
            "type": type(exc).__name__,
            "message": str(exc),
            "reason": details.get("reason"),
        },
        "refresh_failure": {
            "reason": details.get("reason"),
            "time": details.get("time"),
            "cycle_id": details.get("cycle_id"),
            "previous_cycle_id": details.get("previous_cycle_id"),
            "order_ids": order_ids,
            "orders": refresh_orders,
            "state": dict(details.get("state") or {}),
        },
        "abort_details": details,
        "run_metadata": {
            "command": command,
            "generated_at": datetime.now().isoformat(timespec="seconds"),
            "instrument": getattr(partial, "instrument", None),
            "label": getattr(partial, "label", ""),
            "requested_start": getattr(partial, "start", None),
            "requested_end": getattr(partial, "end", None),
            # The replay records its own requested/processed counts: with a
            # single-pass feed the total is only known from a metadata scan, so
            # the engine's detail is more accurate than the partial result.
            "requested_bars": (
                details.get("requested_bars")
                if details.get("requested_bars") is not None
                else getattr(partial, "bars", None)
            ),
            "bars_processed": details.get("bars_processed"),
            "last_processed_bar": details.get("last_processed_bar"),
            "aborted_at": details.get("time"),
            "performance_valid": False,
            "missing_settings": missing_settings,
        },
        "partial_result": {
            "status": ABORTED_STATUS,
            "partial": True,
            "metrics": None,
            "metrics_valid": False,
            "metrics_note": _METRICS_NOTE,
            "bars_processed": details.get("bars_processed"),
            "trades": [trade.to_dict() for trade in trades],
            "trades_count": len(trades),
            "equity_curve": equity_curve,
            "cycles": cycles,
            "warnings": warnings,
        },
        "audit_events": {
            "cancelled": of_action("CANCELLED"),
            "cancel_failed": of_action("CANCEL_FAILED"),
            "refresh_blocked": of_action("REFRESH_BLOCKED"),
            "all": events,
        },
    }


def _reserve_unique_path(target: Path) -> Path:
    """Claim a fresh file name, never an existing one (``O_EXCL``)."""
    candidates = [target]
    stem, extension = target.stem, target.suffix
    for index in range(2, 1000):
        candidates.append(target.with_name(f"{stem}-{index}{extension}"))
    for candidate in candidates:
        try:
            handle = os.open(candidate, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            continue
        os.close(handle)
        return candidate
    raise RefreshAuditError(f"no free report name available for {target}", path=target)


def write_json_atomic(payload: Mapping[str, object], path: str | Path) -> Path:
    """Serialise ``payload`` to a new file atomically; never overwrite."""
    target = Path(path)
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise RefreshAuditError(
            f"cannot create report directory {target.parent}: "
            f"{type(exc).__name__}: {exc}",
            path=target,
        ) from exc

    reserved = _reserve_unique_path(target)
    handle, temp_name = tempfile.mkstemp(
        prefix=f".{reserved.name}.", suffix=".tmp", dir=str(reserved.parent)
    )
    os.close(handle)
    temp = Path(temp_name)
    try:
        with temp.open("w", encoding="utf-8", newline="\n") as stream:
            json.dump(payload, stream, indent=2, sort_keys=True, allow_nan=False)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp, reserved)
    except BaseException as exc:
        # The fragment is not a valid report: remove both the temporary file
        # and the empty name reservation taken in this call.
        for leftover in (temp, reserved):
            try:
                if leftover.exists():
                    leftover.unlink()
            except OSError:
                pass
        raise RefreshAuditError(
            f"could not write report {reserved}: {type(exc).__name__}: {exc}",
            path=reserved,
        ) from exc
    return reserved


def write_refresh_failure_report(
    exc: BaseException,
    path: str | Path,
    *,
    command: str | None = None,
) -> Path:
    """Persist the ABORTED audit of ``exc`` next to (never over) ``path``."""
    report = build_refresh_failure_report(exc, command=command)
    try:
        return write_json_atomic(report, path)
    except RefreshAuditError as save_error:
        raise RefreshAuditError(
            str(save_error), path=save_error.path, original=exc
        ) from save_error
