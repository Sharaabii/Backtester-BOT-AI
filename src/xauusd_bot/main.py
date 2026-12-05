"""Command-line entry points for streaming replay, research and inspection."""

from __future__ import annotations

import argparse
import json
import sys
from uuid import uuid4
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from .audit import (
    RefreshAuditError,
    refresh_failure_path,
    write_json_atomic,
    write_refresh_failure_report,
)
from .backtest import (
    BacktestError,
    PendingInvalidationFailed,
    RefreshCancelFailed,
    SessionCloseMissed,
    prepare_data,
    run_simulation,
    write_equity_csv,
    write_trades_csv,
)
from .config import ConfigError, Settings, load_settings, validate_settings
from .data_quality import analyse, strip_private
from .experiments import (
    DEFAULT_TOLERANCES_PIPS,
    ExperimentAborted,
    run_experiments,
)
from .levels import last_closed_levels
from .market_data import (
    Candle,
    CsvProvider,
    MarketDataError,
    Timeframe,
    candles_from_path,
)
from .period_sources import NativePeriodCandleFeed
from .time_utils import format_user_datetime, parse_user_datetime

from .reporting import (
    format_backtest,
    format_cycle,
    format_data_report,
    format_levels,
    format_state,
    format_table,
    write_json_report,
)
from .state import BotState, StateError
from .streaming import CsvReplayFeed
from .systems.levels import NumericLineGenerationSystem
from .strategy import Strategy
from .webui.broker_profile import BrokerProfileStore, apply_broker_profile
from .research_governance import append_oos_exposure, build_run_provenance


def _settings(args: argparse.Namespace) -> Settings:
    settings = load_settings(args.config)
    spread = getattr(args, "spread", None)
    if spread is not None:
        settings = validate_settings(
            replace(settings, costs=replace(settings.costs, spread_price=spread))
        )
    return settings


def _new_report_path(project_root: str | Path, stem: str) -> Path:
    """Generate a unique report path so a new run never overwrites history."""
    directory = Path(project_root) / "reports"
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    return directory / f"{stem}_{stamp}_{uuid4().hex[:8]}.json"


def _include_broker_profile_warnings(result: object, args: argparse.Namespace) -> None:
    """Ensure hypothetical broker assumptions are visible in CLI output."""
    profile = getattr(args, "_broker_simulation_profile", {}) or {}
    warnings = list(profile.get("warnings") or []) if isinstance(profile, dict) else []
    if not warnings or not hasattr(result, "warnings"):
        return
    current = list(getattr(result, "warnings", ()) or ())
    setattr(result, "warnings", tuple(dict.fromkeys([*current, *warnings])))


def _simulation_settings(args: argparse.Namespace) -> Settings:
    """Apply the saved broker-simulation profile to a CLI replay only.

    If no profile has been saved yet, the clearly hypothetical default profile
    is used. The YAML configuration remains unchanged. An explicit CLI spread
    override takes precedence over the profile's single-price fallback.
    """
    settings = _settings(args)
    profile_path = Path(settings.project_root) / "state" / "broker_simulation_profile.json"
    try:
        profile = BrokerProfileStore(profile_path).load()
        settings = apply_broker_profile(settings, profile)
        setattr(args, "_broker_simulation_profile", profile)
    except (OSError, ValueError) as exc:
        raise ConfigError(f"broker simulation profile could not be applied: {exc}") from exc
    spread = getattr(args, "spread", None)
    if spread is not None:
        settings = validate_settings(
            replace(settings, costs=replace(settings.costs, spread_price=spread))
        )
    return settings


def _candles(settings: Settings, override: str | None) -> list[Candle | BidAskCandle]:
    """Eager load for inspection commands (levels, candidates, data report).

    The historical *replay* does not use this: it consumes a single-pass
    :class:`CsvReplayFeed` so no future candle is ever materialised.
    """
    path = override or str(settings.data_path())
    return candles_from_path(path)


def _replay_feed(settings: Settings, override: str | None) -> CsvReplayFeed:
    """The production replay data path: one strictly validated row at a time."""
    path = override or str(settings.data_path())
    return CsvReplayFeed(path, instrument=settings.instrument)


def _as_of(args: argparse.Namespace, settings: Settings) -> datetime:
    if args.as_of:
        return parse_user_datetime(args.as_of, settings.data.display_timezone)
    return datetime.now(ZoneInfo(settings.data.display_timezone)).astimezone(
        timezone.utc
    ).replace(tzinfo=None)


def _print_json(payload: object) -> None:
    print(json.dumps(payload, indent=2, sort_keys=True))


def cmd_config(args: argparse.Namespace) -> int:
    settings = _settings(args)
    payload = settings.to_dict()
    payload["missing_settings"] = list(settings.missing_settings())
    payload["live_guard"] = list(settings.live_guard_reasons())
    payload["data_path"] = str(settings.data_path())
    _print_json(payload)
    return 0


def cmd_data_report(args: argparse.Namespace) -> int:
    settings = _settings(args)
    path = Path(args.csv or settings.data_path())
    candles = _candles(settings, str(path))
    report = analyse(
        candles,
        source=str(path),
        instrument=settings.instrument,
        timeframe=settings.data.base_timeframe,
        price_series=settings.backtest.input_price_series,
    )
    print(format_data_report(report))
    if args.json:
        target = write_json_report(strip_private(report), args.json)
        print(f"\nJSON report written to {target}")
    return 0


def _project_path(value: str | Path | None, configured: Path | None, settings: Settings) -> Path | None:
    if value is None or value == "":
        return configured
    path = Path(value)
    return path if path.is_absolute() else Path(settings.project_root) / path


def cmd_levels(args: argparse.Namespace) -> int:
    settings = _settings(args)
    monthly_path = _project_path(args.monthly_csv, settings.monthly_levels_path(), settings)
    weekly_path = _project_path(args.weekly_csv, settings.weekly_levels_path(), settings)
    if monthly_path is None or weekly_path is None:
        raise ConfigError("native data.monthly_levels_csv and data.weekly_levels_csv must be configured")
    as_of = _as_of(args, settings)
    candle_source = NativePeriodCandleFeed(monthly_path, weekly_path, settings.instrument)
    line_system = NumericLineGenerationSystem(
        settings.instrument, source_metadata=candle_source.metadata
    )
    line_system.consume(candle_source.advance_to(as_of))
    monthly, weekly = line_system.level_sets()
    for line in format_levels(monthly, "MONTHLY") + [""] + format_levels(weekly, "WEEKLY"):
        print(line)
    print(
        f"\nAs of {format_user_datetime(as_of, settings.data.display_timezone)} "
        f"({settings.data.display_timezone}); source timestamps UTC"
    )
    return 0


def _last_completed_m15_close(candles: list[Candle], as_of: datetime) -> float | None:
    """Return the last M15 close known at ``as_of`` (never a forming bar)."""
    completed = [
        candle for candle in candles
        if candle.open_time + timedelta(minutes=15) <= as_of
    ]
    return completed[-1].close if completed else None


def cmd_candidates(args: argparse.Namespace) -> int:
    settings = _settings(args)
    monthly_path = _project_path(args.monthly_csv, settings.monthly_levels_path(), settings)
    weekly_path = _project_path(args.weekly_csv, settings.weekly_levels_path(), settings)
    if monthly_path is None or weekly_path is None:
        raise ConfigError("native data.monthly_levels_csv and data.weekly_levels_csv must be configured")
    as_of = _as_of(args, settings)
    candle_source = NativePeriodCandleFeed(monthly_path, weekly_path, settings.instrument)
    line_system = NumericLineGenerationSystem(
        settings.instrument, source_metadata=candle_source.metadata
    )
    line_system.consume(candle_source.advance_to(as_of))
    monthly, weekly = line_system.level_sets()
    state = (
        BotState.load(args.state, instrument=settings.instrument)
        if args.state
        else BotState(instrument=settings.instrument)
    )
    # The only defensible "current price" without a broker is the last known
    # M15 execution-feed close at or before `as_of`. M15 is never used to build
    # Monthly/Weekly lines.
    market_price = args.price
    if market_price is None:
        candles = _candles(settings, None)
        market_price = _last_completed_m15_close(candles, as_of)
    result = Strategy(settings).evaluate_levels(
        monthly, weekly, as_of, state, market_price
    )
    if args.json:
        _print_json(result.to_dict())
    else:
        print("\n".join(format_cycle(result, display_timezone=settings.data.display_timezone)))
    return 0


def _parse_tolerances(raw: str | None) -> tuple[float, ...]:
    """Parse the CLI's tolerance-only experiment grid with clear errors."""
    if raw is None:
        return DEFAULT_TOLERANCES_PIPS
    parts = [part.strip() for part in raw.split(",")]
    if not parts or any(not part for part in parts):
        raise ConfigError("--tolerances must be a comma-separated list of positive numbers")
    try:
        values = tuple(float(part) for part in parts)
    except ValueError as exc:
        raise ConfigError("--tolerances must contain only numeric values") from exc
    if any(not value > 0 or value in (float("inf"), float("-inf")) or value != value for value in values):
        raise ConfigError("--tolerances must contain finite positive numbers")
    if len(set(values)) != len(values):
        raise ConfigError("--tolerances must not contain duplicate values")
    return values


def _window(
    args: argparse.Namespace, settings: Settings
) -> tuple[datetime | None, datetime | None, str]:
    period = getattr(args, "period", None)
    if period in ("development", "validation", "out_of_sample"):
        start, end = settings.backtest.bounds(period, settings.data.display_timezone)
        return start, end, period
    try:
        start = parse_user_datetime(args.start, settings.data.display_timezone) if args.start else None
        end = parse_user_datetime(args.end, settings.data.display_timezone, end_of_day=True) if args.end else None
    except ValueError as exc:
        raise ConfigError("--start and --end must be ISO dates or ISO timestamps") from exc
    return start, end, getattr(args, "label", "") or "custom"


def _write_refresh_audit(
    exc: BaseException, report: str | None, *, command: str
) -> Path | None:
    """Persist the ABORTED audit, reporting a write failure separately.

    The replay exception itself is never dropped: the caller reports it as the
    original failure and only this line describes the separate save error.
    """
    try:
        return write_refresh_failure_report(
            exc, refresh_failure_path(report), command=command
        )
    except RefreshAuditError as save_error:
        print(
            f"WARNING: the aborted-refresh audit could not be written: {save_error}",
            file=sys.stderr,
        )
        return None


def _record_oos_exposure(
    settings: Settings,
    *,
    source: str,
    label: str,
    start: datetime | None,
    end: datetime | None,
    dataset_path: str | Path,
    official_period: bool = False,
    tolerance: float | None = None,
) -> dict[str, object] | None:
    """Log any CLI run that exposes the configured OOS window."""
    oos_start, oos_end = settings.backtest.bounds(
        "out_of_sample", settings.data.display_timezone
    )
    requested_start = start or datetime.min
    requested_end = end or datetime.max
    if requested_end < oos_start or requested_start > oos_end:
        return None
    try:
        return append_oos_exposure(
            Path(settings.project_root) / "state" / "oos_exposure.jsonl",
            source=source,
            run_id=f"cli-{uuid4().hex[:16]}",
            period="out_of_sample" if official_period else "manual_range_overlap",
            start=(
                format_user_datetime(start, settings.data.display_timezone)
                if start is not None else "DATASET_START"
            ),
            end=(
                format_user_datetime(end, settings.data.display_timezone)
                if end is not None else "DATASET_END"
            ),
            dataset_path=dataset_path,
            effective_settings=settings.to_dict(),
            source_root=Path(settings.project_root) / "src" / "xauusd_bot",
            metadata={
                "label": label,
                "confluence_tolerance_pips": tolerance,
                "display_timezone": settings.data.display_timezone,
                "time_basis": "display_timezone_with_offset",
            },
        )
    except (OSError, ValueError) as exc:
        print(f"WARNING: OOS exposure could not be recorded: {exc}", file=sys.stderr)
        return {"status": "LOG_WRITE_FAILED", "error": str(exc)}


def cmd_backtest(args: argparse.Namespace) -> int:
    settings = _simulation_settings(args)
    if not args.report:
        args.report = str(_new_report_path(settings.project_root, "backtest"))
    if args.tolerance is not None:
        settings = settings.with_overrides(
            confluence_tolerance_pips=args.tolerance,
        )
    feed = _replay_feed(settings, args.csv)
    start, end, label = _window(args, settings)
    oos_record = _record_oos_exposure(
        settings,
        source="cli-backtest",
        label=label,
        start=start,
        end=end,
        dataset_path=args.csv or settings.data_path(),
        official_period=getattr(args, "period", None) == "out_of_sample",
        tolerance=settings.strategy.confluence_tolerance_pips,
    )
    try:
        result = run_simulation(
            feed, settings, start=start, end=end, label=label
        )
    except RefreshCancelFailed as exc:
        # Handled before the generic BacktestError: the audit is the only
        # record of an incomplete replay, and it never targets the successful
        # report path.
        print(f"Backtest aborted (refresh cancel failure): {exc}", file=sys.stderr)
        print(
            "No performance report was produced: this run is INCOMPLETE and "
            "its partial figures are not a valid result.",
            file=sys.stderr,
        )
        path = _write_refresh_audit(exc, args.report, command="backtest")
        if path is not None:
            print(f"Aborted-refresh audit written to {path}", file=sys.stderr)
        return 3
    except SessionCloseMissed as exc:
        print(
            f"Backtest aborted (mandatory session-flat window missed): {exc}",
            file=sys.stderr,
        )
        print(
            "No performance report was produced: an active order or position "
            "crossed a required flat deadline without a valid close bar.",
            file=sys.stderr,
        )
        path = _write_refresh_audit(exc, args.report, command="backtest")
        if path is not None:
            print(f"Aborted-session-close audit written to {path}", file=sys.stderr)
        return 3
    except PendingInvalidationFailed as exc:
        print(
            f"Backtest aborted (pending invalidation failure): {exc}",
            file=sys.stderr,
        )
        print(
            "No performance report was produced: this run is INCOMPLETE and "
            "its partial figures are not a valid result.",
            file=sys.stderr,
        )
        path = _write_refresh_audit(exc, args.report, command="backtest")
        if path is not None:
            print(f"Aborted-pending-invalidation audit written to {path}", file=sys.stderr)
        return 3
    except BacktestError as exc:
        print(f"Backtest failed: {exc}", file=sys.stderr)
        return 2
    _include_broker_profile_warnings(result, args)
    print(format_backtest(result))
    if args.report:
        payload = result.to_dict()
        payload["broker_simulation_profile"] = getattr(args, "_broker_simulation_profile", None)
        payload["run_provenance"] = build_run_provenance(
            dataset_path=args.csv or settings.data_path(),
            source_root=Path(settings.project_root) / "src" / "xauusd_bot",
            effective_settings=settings.to_dict(),
        )
        if oos_record is not None:
            payload["research_governance"] = {"oos_exposure": oos_record}
        if args.summary_only:
            # Keeps the report readable: the per-candidate audit trail is
            # omitted, but every trade and every summary figure remains.
            payload.pop("cycles", None)
            payload.pop("evaluations", None)
            payload["candidate_summary"] = result.metrics.get("candidates")
        path = write_json_report(payload, args.report)
        print(f"\nJSON report written to {path}")
    if args.trades_csv:
        path = write_trades_csv(result.trades, args.trades_csv)
        print(f"Trade log written to {path} ({len(result.trades)} rows)")
    if args.equity_csv:
        path = write_equity_csv(result.equity_curve, args.equity_csv)
        print(f"Equity curve written to {path} ({len(result.equity_curve)} rows)")
    return 0


def cmd_paper(args: argparse.Namespace) -> int:
    settings = _simulation_settings(args)
    if settings.execution.mode != "simulation":
        print(
            "Paper replay requires execution.mode: simulation. Live mode is not "
            "exercised by this command.",
            file=sys.stderr,
        )
        return 2
    _record_oos_exposure(
        settings,
        source="cli-paper",
        label="paper-full-history",
        start=None,
        end=None,
        dataset_path=args.csv or settings.data_path(),
        tolerance=settings.strategy.confluence_tolerance_pips,
    )
    result = run_simulation(_replay_feed(settings, args.csv), settings, label="paper")
    _include_broker_profile_warnings(result, args)
    print("PAPER REPLAY over historical candles - no live broker is contacted.")
    profile = getattr(args, "_broker_simulation_profile", {}) or {}
    print(f"Broker simulation profile: {profile.get('profile_status', 'UNKNOWN')} — {profile.get('profile_name', 'not set')}")
    print(format_backtest(result))
    print("\nRecent simulated actions:")
    for event in result.order_events[-20:]:
        print("  " + json.dumps(event, sort_keys=True))
    return 0


def cmd_experiments(args: argparse.Namespace) -> int:
    settings = _simulation_settings(args)
    path = args.csv or str(settings.data_path())

    def fresh_feed() -> CsvReplayFeed:
        """A new single-pass feed for one experiment evaluation.

        Production Experiments never materialise the dataset: a single-pass
        feed cannot be rewound, so every evaluation opens the CSV again and
        starts from the first warm-up row.
        """
        return CsvReplayFeed(path, instrument=settings.instrument)

    tolerances = _parse_tolerances(args.tolerances)
    profile = getattr(args, "_broker_simulation_profile", {}) or {}
    for warning in profile.get("warnings", []):
        print(f"BROKER SIMULATION WARNING: {warning}", file=sys.stderr)

    report_path = args.report or str(_new_report_path(settings.project_root, "experiments"))
    def log_experiment_oos(run_settings: Settings, label: str, start: datetime, end: datetime) -> None:
        _record_oos_exposure(
            run_settings,
            source="cli-experiments",
            label=label,
            start=start,
            end=end,
            dataset_path=path,
            official_period=True,
            tolerance=run_settings.strategy.confluence_tolerance_pips,
        )

    try:
        payload = run_experiments(
            fresh_feed,
            settings,
            tolerances=tolerances,
            progress=lambda message: print(message, flush=True),
            abort_report=report_path,
            oos_exposure_logger=log_experiment_oos,
            broker_profile=getattr(args, "_broker_simulation_profile", None),
        )
    except ExperimentAborted as exc:
        print(f"Experiments aborted: {exc}", file=sys.stderr)
        print(
            f"{len(exc.completed_rows)} experiment(s) had completed before the "
            "abort; no further combination was run.",
            file=sys.stderr,
        )
        if exc.audit_path is not None:
            print(
                f"Aborted-refresh audit written to {exc.audit_path}", file=sys.stderr
            )
        partial_payload: dict[str, object] = {
            "status": "ABORTED",
            "partial": True,
            "error": {
                "type": type(exc.original).__name__,
                "message": str(exc.original),
            },
            "failed_run": exc.failed_run,
            "completed_count": len(exc.completed_rows),
            "completed_rows": exc.completed_rows,
            "audit_path": str(exc.audit_path) if exc.audit_path else None,
        }
        try:
            grid_path = write_json_atomic(
                partial_payload,
                refresh_failure_path(report_path, suffix=".grid_aborted"),
            )
        except RefreshAuditError as save_error:
            print(
                f"WARNING: the aborted grid report could not be written: {save_error}",
                file=sys.stderr,
            )
        else:
            print(f"Aborted grid report written to {grid_path}", file=sys.stderr)
        return 3

    payload["run_provenance"] = build_run_provenance(
        dataset_path=path,
        source_root=Path(settings.project_root) / "src" / "xauusd_bot",
        effective_settings=settings.to_dict(),
    )
    payload["broker_simulation_profile"] = getattr(args, "_broker_simulation_profile", None)

    columns = [
        "confluence_tolerance_pips",
        "entry_selection",
        "credit_consumption",
        "trades",
        "win_rate",
        "gross_profit",
        "total_costs",
        "net_profit",
        "profit_factor",
        "max_balance_drawdown",
    ]
    print("\n=== Development grid (exploratory, not approved) ===")
    print(format_table(payload["development_grid"], columns))  # type: ignore[arg-type]
    print("\n=== Validation shortlist ===")
    print(format_table(payload["validation_shortlist"], columns))  # type: ignore[arg-type]
    print("\n=== Selected on validation (in-sample choice) ===")
    chosen = payload["selected_on_validation"]
    print(format_table([chosen] if chosen else [], columns))  # type: ignore[list-item]
    print("\n=== Out-of-sample (reported once) ===")
    oos = payload["out_of_sample"]
    print(format_table([oos] if oos else [], columns))  # type: ignore[list-item]
    print("\n=== Cost sensitivity (development, selected combination) ===")
    print(
        format_table(
            payload["cost_sensitivity"],  # type: ignore[arg-type]
            ["spread_price", "trades", "win_rate", "gross_profit", "net_profit", "profit_factor"],
        )
    )
    print("\nNotes:")
    for note in payload["selection_notes"]:  # type: ignore[union-attr]
        print(f"  - {note}")
    path = write_json_report(payload, report_path)
    print(f"\nJSON report written to {path}")
    return 0


def cmd_state(args: argparse.Namespace) -> int:
    state = BotState.load(args.state)
    if args.json:
        _print_json(state.to_dict())
    else:
        print(format_state(state))
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="xauusd-bot",
        description="Causal streaming replay for Dynamic Monthly and Monthly+Weekly XAUUSD levels.",
    )
    parser.add_argument(
        "--config",
        default="config/default.yaml",
        help="YAML config path (default: config/default.yaml)",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    config_parser = sub.add_parser("config-check", help="print resolved config")
    config_parser.set_defaults(func=cmd_config)

    data_parser = sub.add_parser(
        "data-report", help="historical data quality report"
    )
    data_parser.add_argument("--csv", help="override the configured CSV feed")
    data_parser.add_argument("--json", help="write the report as JSON")
    data_parser.set_defaults(func=cmd_data_report)

    levels_parser = sub.add_parser("levels", help="print current Monthly/Weekly levels")
    levels_parser.add_argument("--monthly-csv", help="override the native Monthly level source")
    levels_parser.add_argument("--weekly-csv", help="override the native Weekly level source")
    levels_parser.add_argument("--as-of", help="ISO date/time in the configured display timezone (default Asia/Tehran)")
    levels_parser.set_defaults(func=cmd_levels)

    candidates_parser = sub.add_parser(
        "candidates", help="evaluate confluence and standalone candidates"
    )
    candidates_parser.add_argument("--monthly-csv", help="override the native Monthly level source")
    candidates_parser.add_argument("--weekly-csv", help="override the native Weekly level source")
    candidates_parser.add_argument("--as-of", help="ISO date/time in the configured display timezone (default Asia/Tehran)")
    candidates_parser.add_argument("--state", help="state file to read used lines from")
    candidates_parser.add_argument(
        "--price", type=float, help="market price for order direction"
    )
    candidates_parser.add_argument("--json", action="store_true")
    candidates_parser.set_defaults(func=cmd_candidates)

    backtest_parser = sub.add_parser("backtest", help="run a deterministic replay")
    backtest_parser.add_argument("--csv", help="override the configured CSV feed")
    backtest_parser.add_argument("--start", help="ISO start timestamp (inclusive)")
    backtest_parser.add_argument("--end", help="ISO end timestamp (inclusive)")
    backtest_parser.add_argument(
        "--period",
        choices=("development", "validation", "out_of_sample"),
        help="use one of the protocol periods from the config",
    )
    backtest_parser.add_argument("--label", help="label stored in the report")
    backtest_parser.add_argument("--spread", type=float, help="override spread (price units)")
    backtest_parser.add_argument(
        "--tolerance", type=float, help="EXPLORATORY confluence tolerance in pips"
    )
    backtest_parser.add_argument(
        "--report", default=None, help="JSON report path (new unique file by default; existing files are never overwritten)"
    )
    backtest_parser.add_argument("--trades-csv", help="write the trade log as CSV")
    backtest_parser.add_argument("--equity-csv", help="write the equity curve as CSV")
    backtest_parser.add_argument(
        "--summary-only",
        action="store_true",
        help="omit the per-candidate audit trail from the JSON report",
    )
    backtest_parser.set_defaults(func=cmd_backtest)

    paper_parser = sub.add_parser("paper", help="paper replay (simulation only)")
    paper_parser.add_argument("--csv", help="override the configured CSV feed")
    paper_parser.set_defaults(func=cmd_paper)

    experiments_parser = sub.add_parser(
        "experiments", help="parameter-sensitivity grid over confluence tolerance"
    )
    experiments_parser.add_argument("--csv", help="override the configured CSV feed")
    experiments_parser.add_argument("--tolerances", help="comma-separated pips, e.g. 20,25,30")
    experiments_parser.add_argument("--spread", type=float, help="override spread")
    experiments_parser.add_argument("--report", help="write the full grid as JSON")
    experiments_parser.set_defaults(func=cmd_experiments)

    state_parser = sub.add_parser("state", help="inspect a persisted state file")
    state_parser.add_argument("--state", default="state/state.json")
    state_parser.add_argument("--json", action="store_true")
    state_parser.set_defaults(func=cmd_state)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except RefreshCancelFailed as exc:
        # Fallback for any command that reaches a replay without its own
        # handler (for example the paper replay).
        print(f"error: {exc}", file=sys.stderr)
        path = _write_refresh_audit(exc, None, command="cli")
        if path is not None:
            print(f"Aborted-refresh audit written to {path}", file=sys.stderr)
        return 3
    except SessionCloseMissed as exc:
        print(f"error: {exc}", file=sys.stderr)
        path = _write_refresh_audit(exc, None, command="cli")
        if path is not None:
            print(f"Aborted-session-close audit written to {path}", file=sys.stderr)
        return 3
    except PendingInvalidationFailed as exc:
        print(f"error: {exc}", file=sys.stderr)
        path = _write_refresh_audit(exc, None, command="cli")
        if path is not None:
            print(f"Aborted-pending-invalidation audit written to {path}", file=sys.stderr)
        return 3
    except (ConfigError, MarketDataError, StateError, BacktestError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
