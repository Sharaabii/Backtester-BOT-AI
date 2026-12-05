"""Causal parameter-sensitivity experiments for the confirmed V1 strategy.

Only confluence tolerance remains an experimental parameter. Entry-line
selection (First-Touch) and zone-wide directional credit consumption are fixed
strategy rules, not experiment dimensions. Each evaluation receives a fresh
streaming feed and independent engine state.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime
import hashlib
import json
import math
from pathlib import Path
from typing import Callable, Mapping, Sequence

from .audit import (
    RefreshAuditError,
    refresh_failure_path,
    write_refresh_failure_report,
)
from .backtest import (
    BacktestResult,
    PendingInvalidationFailed,
    RefreshCancelFailed,
    SessionCloseMissed,
    run_simulation,
)
from .config import Settings, validate_settings
from .market_data import Candle
from .streaming import ReplayFeed

Progress = Callable[[str], None]

#: ``run_experiments`` accepts an explicit candle sequence (library and test
#: callers) or a factory that returns a *new* feed for every evaluation.  The
#: production CLI always passes a factory, so each evaluation re-reads the CSV
#: from its first warm-up row through its own ``CsvReplayFeed``.
FeedFactory = Callable[[], ReplayFeed]
ExperimentSource = Sequence[Candle] | FeedFactory

DEFAULT_TOLERANCES_PIPS = (20.0, 25.0, 30.0)
MIN_TRADES_FOR_SELECTION = 30
TOP_N_FOR_VALIDATION = 5


def combo_settings(base: Settings, tolerance: float) -> Settings:
    """Apply the only remaining experimental strategy parameter."""
    return base.with_overrides(confluence_tolerance_pips=tolerance)


def effective_settings_sha256(settings: Settings) -> str:
    """Stable hash of every effective setting (canonical serialisation)."""
    payload = json.dumps(
        settings.to_dict(), sort_keys=True, separators=(",", ":")
    ).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def _row(
    result: BacktestResult,
    period: str,
    tolerance: float,
    settings_sha256: str,
) -> dict[str, object]:
    summary = result.summary()
    summary.update(
        {
            "status": "COMPLETED",
            "partial": False,
            "period": period,
            "confluence_tolerance_pips": tolerance,
            "entry_selection": "automatic_first_touch",
            "credit_consumption": "confluence_zone_same_direction",
            "effective_settings_sha256": settings_sha256,
        }
    )
    return summary


class ExperimentAborted(RuntimeError):
    """A grid run stopped at a failed refresh; finished rows are preserved.

    The completed rows would otherwise be lost with the in-memory ``rows``
    list, and the next grid combination would never run silently.
    """

    def __init__(
        self,
        message: str,
        *,
        completed_rows: Sequence[dict[str, object]],
        failed_run: dict[str, object],
        original: BaseException,
        audit_path: Path | None = None,
    ) -> None:
        super().__init__(message)
        self.completed_rows = list(completed_rows)
        self.failed_run = dict(failed_run)
        self.original = original
        self.audit_path = audit_path


def run_experiments(
    source: ExperimentSource,
    base_settings: Settings,
    *,
    tolerances: Sequence[float] = DEFAULT_TOLERANCES_PIPS,
    progress: Progress | None = None,
    abort_report: str | Path | None = None,
    oos_exposure_logger: Callable[[Settings, str, datetime, datetime], None] | None = None,
    broker_profile: Mapping[str, object] | None = None,
) -> dict[str, object]:
    say = progress or (lambda _message: None)
    normalized_tolerances: list[float] = []
    seen_tolerances: set[float] = set()
    for raw_value in tolerances:
        if isinstance(raw_value, bool):
            raise ValueError("confluence tolerances must be finite positive numbers")
        try:
            value = float(raw_value)
        except (TypeError, ValueError) as exc:
            raise ValueError("confluence tolerances must be finite positive numbers") from exc
        if not math.isfinite(value) or value <= 0:
            raise ValueError("confluence tolerances must be finite positive numbers")
        if value in seen_tolerances:
            raise ValueError(f"duplicate confluence tolerance: {value:g} pips")
        seen_tolerances.add(value)
        normalized_tolerances.append(value)
    if not normalized_tolerances:
        raise ValueError("at least one confluence tolerance is required")
    tolerances = tuple(normalized_tolerances)
    #: ``None`` means the caller supplied an explicit candle sequence; a factory
    #: is called once per evaluation instead.
    new_feed: FeedFactory | None = source if callable(source) else None
    candles: Sequence[Candle] | None = (
        None if new_feed is not None else source  # type: ignore[assignment]
    )

    def run(period: str, settings: Settings, label: str) -> BacktestResult:
        # Level sets are built incrementally inside each replay, so no
        # full-history PreparedData table is built or passed here.  Each
        # evaluation opens its own feed and builds its own Strategy,
        # PaperBroker, BotState, aggregator and fill accounting, so nothing
        # can leak from one combination into the next.
        start, end = base_settings.backtest.bounds(
            period, base_settings.data.display_timezone
        )
        if period == "out_of_sample" and oos_exposure_logger is not None:
            oos_exposure_logger(settings, label, start, end)
        feed = new_feed() if new_feed is not None else source
        return run_simulation(feed, settings, start=start, end=end, label=label)

    development_bounds = base_settings.backtest.bounds(
        "development", base_settings.data.display_timezone
    )
    validation_bounds = base_settings.backtest.bounds(
        "validation", base_settings.data.display_timezone
    )
    oos_bounds = base_settings.backtest.bounds(
        "out_of_sample", base_settings.data.display_timezone
    )
    if candles is not None:
        # Only an explicit sequence can be sampled without reading ahead: a
        # single-pass feed must not be consumed to run a pre-flight check.
        for name, (start, end) in (
            ("development", development_bounds),
            ("validation", validation_bounds),
            ("out_of_sample", oos_bounds),
        ):
            if not any(
                start <= candle.open_time <= end
                for candle in candles[:: max(1, len(candles) // 5000)]
            ):
                say(f"WARNING: no sampled candles inside the {name} period")

    rows: list[dict[str, object]] = []
    total = len(tolerances)
    index = 0
    #: Effective-setting hashes seen on Development.  Only genuinely distinct
    #: combinations may be ranked; a duplicate would double-weight a strategy
    #: in the shortlist.
    seen_effective: dict[str, float] = {}
    for tolerance in tolerances:
        key = effective_settings_sha256(combo_settings(base_settings, tolerance))
        if key in seen_effective:
            raise ValueError(
                "duplicate effective settings: tolerance "
                f"{tolerance:g} pips resolves to the same configuration as "
                f"{seen_effective[key]:g} pips ({key[:12]})"
            )
        seen_effective[key] = tolerance

    def attempt(
        period: str,
        settings: Settings,
        label: str,
        decision: dict[str, object],
    ) -> BacktestResult:
        """Run one grid experiment; a failed refresh stops the whole grid.

        Completed rows are carried on the raised exception so a caller can
        persist them, and no further combination is started.
        """
        try:
            return run(period, settings, label)
        except RefreshCancelFailed as exc:
            failed: dict[str, object] = dict(decision)
            failed.update(
                {
                    "status": "ABORTED",
                    "partial": True,
                    "period": period,
                    "label": label,
                    "error": str(exc),
                    "order_ids": list(exc.details.get("order_ids") or []),
                    "bars_processed": exc.details.get("bars_processed"),
                    "requested_bars": exc.details.get("requested_bars"),
                }
            )
            audit_path: Path | None = None
            if abort_report is not None:
                try:
                    audit_path = write_refresh_failure_report(
                        exc,
                        refresh_failure_path(abort_report),
                        command="experiments",
                    )
                except RefreshAuditError as save_error:
                    failed["audit_write_error"] = str(save_error)
            failed["audit_path"] = str(audit_path) if audit_path else None
            raise ExperimentAborted(
                f"experiment {label} ({period}) was aborted by a failed level "
                "refresh; the remaining combinations were not run",
                completed_rows=[dict(row) for row in rows],
                failed_run=failed,
                original=exc,
                audit_path=audit_path,
            ) from exc
        except SessionCloseMissed as exc:
            failed: dict[str, object] = dict(decision)
            failed.update({
                "status": "ABORTED",
                "partial": True,
                "period": period,
                "label": label,
                "error": str(exc),
                "reason": exc.details.get("reason"),
                "order_ids": list(exc.details.get("order_ids") or []),
                "bars_processed": exc.details.get("bars_processed"),
                "requested_bars": exc.details.get("requested_bars"),
            })
            audit_path: Path | None = None
            if abort_report is not None:
                try:
                    audit_path = write_refresh_failure_report(
                        exc,
                        refresh_failure_path(abort_report),
                        command="experiments",
                    )
                except RefreshAuditError as save_error:
                    failed["audit_write_error"] = str(save_error)
            failed["audit_path"] = str(audit_path) if audit_path else None
            raise ExperimentAborted(
                f"experiment {label} ({period}) was aborted because a mandatory "
                "session-flat window was missed; remaining combinations were not run",
                completed_rows=[dict(row) for row in rows],
                failed_run=failed,
                original=exc,
                audit_path=audit_path,
            ) from exc
        except PendingInvalidationFailed as exc:
            failed: dict[str, object] = dict(decision)
            failed.update(
                {
                    "status": "ABORTED",
                    "partial": True,
                    "period": period,
                    "label": label,
                    "error": str(exc),
                    "order_ids": list(exc.details.get("order_ids") or []),
                    "bars_processed": exc.details.get("bars_processed"),
                    "requested_bars": exc.details.get("requested_bars"),
                }
            )
            audit_path: Path | None = None
            if abort_report is not None:
                try:
                    audit_path = write_refresh_failure_report(
                        exc,
                        refresh_failure_path(abort_report),
                        command="experiments",
                    )
                except RefreshAuditError as save_error:
                    failed["audit_write_error"] = str(save_error)
            failed["audit_path"] = str(audit_path) if audit_path else None
            raise ExperimentAborted(
                f"experiment {label} ({period}) was aborted by a pending "
                "invalidation failure; the remaining combinations were not run",
                completed_rows=[dict(row) for row in rows],
                failed_run=failed,
                original=exc,
                audit_path=audit_path,
            ) from exc

    for tolerance in tolerances:
        index += 1
        settings = combo_settings(base_settings, tolerance)
        label = f"dev|tol={tolerance:g}|entry=first_touch|credit=zone_directional"
        say(f"[{index}/{total}] development {label}")
        result = attempt(
            "development",
            settings,
            label,
            {"confluence_tolerance_pips": tolerance},
        )
        rows.append(
            _row(result, "development", tolerance, seen_key := effective_settings_sha256(settings))
        )
        seen_effective.setdefault(seen_key, tolerance)

    def net_positive(row: dict[str, object]) -> bool:
        return (row.get("net_profit") or 0.0) > 0

    eligible = [
        row
        for row in rows
        if (row.get("trades") or 0) >= MIN_TRADES_FOR_SELECTION
    ]
    ranked = sorted(eligible, key=lambda row: row.get("net_profit") or 0.0, reverse=True)
    shortlist = ranked[:TOP_N_FOR_VALIDATION]

    validation_rows: list[dict[str, object]] = []
    for row in shortlist:
        tolerance = float(row["confluence_tolerance_pips"])
        settings = combo_settings(base_settings, tolerance)
        label = f"val|tol={tolerance:g}|entry=first_touch|credit=zone_directional"
        say(f"validation {label}")
        result = attempt(
            "validation",
            settings,
            label,
            {"confluence_tolerance_pips": tolerance},
        )
        validation_rows.append(
            _row(result, "validation", tolerance, effective_settings_sha256(settings))
        )

    chosen = max(
        validation_rows,
        key=lambda row: row.get("net_profit") or 0.0,
        default=None,
    )

    oos_row: dict[str, object] | None = None
    if chosen is not None:
        tolerance = float(chosen["confluence_tolerance_pips"])
        settings = combo_settings(base_settings, tolerance)
        label = f"oos|tol={tolerance:g}|entry=first_touch|credit=zone_directional"
        say(f"out-of-sample {label}")
        result = attempt(
            "out_of_sample",
            settings,
            label,
            {"confluence_tolerance_pips": tolerance},
        )
        oos_row = _row(
            result, "out_of_sample", tolerance, effective_settings_sha256(settings)
        )

    # Spread sensitivity is intentionally not run on the primary Bid/Ask feed:
    # its spread is already present in the quotes. Adding a synthetic fixed
    # spread would either do nothing or risk double-counting.
    cost_rows: list[dict[str, object]] = []

    stable = [
        row
        for row in validation_rows
        if (row.get("net_profit") or 0.0) > 0 and net_positive(row)
    ]

    return {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "instrument": base_settings.instrument,
        "broker_simulation_profile": dict(broker_profile) if broker_profile is not None else None,
        "decision_values": {
            "confluence_tolerance_pips": list(tolerances),
            "entry_selection": "automatic_first_touch",
            "credit_consumption": "confluence_zone_same_direction",
        },
        "grid": {
            "active_dimensions": ["confluence_tolerance_pips"],
            "fixed_rules": [
                "automatic_first_touch",
                "confluence_zone_same_direction_credits",
            ],
            "requested_combinations": len(tolerances),
            "unique_evaluations": len(seen_effective),
            "duplicate_combinations_rejected": 0,
            "ignored_legacy_axes": [
                name
                for name in ("confluence_entry_reference", "line_credit_ownership")
                if getattr(base_settings.strategy, name) is not None
            ],
        },
        "periods": base_settings.backtest.to_dict(),
        "fixed_assumptions": {
            "orders": base_settings.to_dict()["orders"],
            "account": base_settings.to_dict()["account"],
            "costs": base_settings.to_dict()["costs"],
            "input_price_series": base_settings.backtest.input_price_series,
            "same_bar_policy": base_settings.backtest.same_bar_policy,
            "overnight_rule": base_settings.backtest.overnight_rule,
        },
        "development_grid": rows,
        "validation_shortlist": validation_rows,
        "selected_on_validation": chosen,
        "out_of_sample": oos_row,
        "cost_sensitivity": cost_rows,
        "selection_notes": [
            "These are exploratory experiments. Only confluence tolerance is varied; "
            "automatic First-Touch selection and zone-wide directional credit "
            "consumption are fixed V1 rules.",
            "Ranking uses the development period only. The shortlist is then "
            "confirmed on the validation period, and the out-of-sample period "
            "is reported once for the single combination that won validation.",
            "Selecting the best of many combinations and then reporting that "
            "same period is in-sample optimisation, not independent evidence.",
            f"{len(stable)} of {len(validation_rows)} shortlisted tolerance "
            "values were net-positive in validation. Cost-sensitivity spread "
            "scenarios were not run because the primary data contains Bid/Ask quotes.",
            f"{len(seen_effective)} unique effective setting(s) were evaluated; "
            "legacy Entry Reference / Credit Ownership values are not grid axes "
            "and are ignored if supplied.",
            *base_settings.deprecation_warnings(),
        ],
    }


def format_rows(rows: Sequence[dict[str, object]], columns: Sequence[str]) -> str:
    if not rows:
        return "(no rows)"
    widths = {
        column: max(len(column), *(len(_cell(row.get(column))) for row in rows))
        for column in columns
    }
    header = "  ".join(column.ljust(widths[column]) for column in columns)
    lines = [header, "  ".join("-" * widths[column] for column in columns)]
    for row in rows:
        lines.append(
            "  ".join(_cell(row.get(column)).ljust(widths[column]) for column in columns)
        )
    return "\n".join(lines)


def _cell(value: object) -> str:
    if value is None:
        return "n/a"
    if isinstance(value, float):
        return f"{value:.2f}"
    if isinstance(value, dict):
        return str(value.get("amount", value))
    return str(value)
