"""Controlled manual-backtest runner for the local Web UI.

One user-triggered backtest at a time.  The runner never decides anything about
the strategy: it validates exactly what the user asked for, builds a per-run
``Settings`` object with the existing configuration API, and calls the existing
``run_simulation``.  Nothing here re-implements strategy, execution or metrics.

Design notes
------------
* **Settings isolation.**  ``Settings`` is a frozen dataclass graph.  Each run
  gets a fresh object built with ``dataclasses.replace`` + ``validate_settings``;
  the loaded configuration and ``config/default.yaml`` are never mutated.
* **One active job.**  ``submit`` refuses a second run while one is executing,
  and a repeated ``client_token`` returns the already-created run instead of
  creating another one.  Nothing is ever launched by opening a page.
* **Background execution.**  The engine call happens on a worker thread, so the
  HTTP server stays responsive and a browser refresh/close cannot cancel a run.
  Progress beyond coarse stage names is not available: ``run_simulation`` has no
  progress hook, and adding one would modify the engine.
* **No overwriting.**  Run data goes through :class:`xauusd_bot.webui.store`,
  which publishes with a no-overwrite primitive.  ``reports/`` and ``state/``
  are never written.
* **Failures stay visible.**  ``RefreshCancelFailed`` becomes an ``ABORTED`` run
  with the engine's own aborted document (built by
  ``audit.build_refresh_failure_report`` and written by *this* module's writer,
  so the known audit-writer issues F1/F2 are not inherited), the partial closed
  trades and the refresh-failure details.  Any other engine error becomes a
  ``FAILED`` run with the exception text in ``meta.error``.
"""

from __future__ import annotations

import secrets
import threading
import inspect
import hashlib
import json
import time
import traceback
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from ..audit import build_refresh_failure_report
from ..backtest import (
    BacktestError,
    PendingInvalidationFailed,
    RefreshCancelFailed,
    SessionCloseMissed,
    prepare_data,
    run_simulation,
    write_equity_csv,
    write_trades_csv,
)
from ..config import ConfigError, Settings, load_settings, validate_settings
from .broker_profile import BrokerProfileStore, apply_broker_profile, validate_broker_profile
from ..systems.event_ledger import EventLedgerError, EventLedgerWriter
from ..systems.advanced_analysis import AdvancedTradeAnalysisSystem, read_event_ledger
from ..research_governance import append_oos_exposure, read_oos_exposures
from ..session_calendar import CalendarError, SessionCalendar, build_calendar
from ..versioning import VERSIONS
from ..market_data import MarketDataError, candles_from_path
from ..streaming import CsvReplayFeed
from ..risk import PIP_SIZE
from ..time_utils import format_user_datetime, parse_user_datetime
from .store import (
    EQUITY_FILENAME,
    EVENTS_FILENAME,
    REPORT_FILENAME,
    TRADES_FILENAME,
    TRADE_ANALYSIS_FILENAME,
    InvalidRunIdError,
    RunNotFoundError,
    RunStore,
    StoreError,
)

#: Currency value of one pip under the fixed project convention (1 pip = $0.10).
PIP_VALUE = PIP_SIZE


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _source_tree_sha256(root: Path) -> str:
    digest = hashlib.sha256()
    for path in sorted(root.rglob("*.py")):
        digest.update(path.relative_to(root).as_posix().encode("utf-8"))
        digest.update(b"\0")
        digest.update(bytes.fromhex(_sha256_file(path)))
    return digest.hexdigest()

ALLOWED_REFERENCES = ("monthly", "weekly", "midpoint")
ALLOWED_OWNERSHIPS = ("monthly", "weekly", "both")
PAYLOAD_KEYS = frozenset(
    {
        "dataset",
        "start",
        "end",
        "stop_loss",
        "take_profit",
        "confluence_tolerance_pips",
        "confluence_entry_reference",
        "line_credit_ownership",
        "label",
        "client_token",
    }
)
MAX_LABEL_LENGTH = 120
MAX_TOKEN_LENGTH = 64
MAX_MONEY = 10_000.0
MAX_TOLERANCE_PIPS = 1_000.0

ACTIVE_STATUSES = ("QUEUED", "RUNNING")

STAGE_QUEUED = "queued"
STAGE_LOADING = "loading_dataset"
STAGE_PREPARING = "preparing_levels"
STAGE_RUNNING = "running_backtest"
STAGE_WRITING = "writing_outputs"
STAGE_DONE = "done"

# Analysis outcome, kept strictly separate from the trading run status. A run is
# COMPLETED/ABORTED because of what the engine did; the analysis artifact has its
# own outcome and its own integrity verdict.
ANALYSIS_STATUS_COMPLETED = "COMPLETED"  # artifact written, ledger valid, measurements usable
ANALYSIS_STATUS_DEGRADED = "DEGRADED"    # artifact written, ledger valid, analysis partial/unmeasurable
ANALYSIS_STATUS_INVALID = "INVALID"      # artifact written but the ledger is not trustworthy
ANALYSIS_STATUS_UNAVAILABLE = "UNAVAILABLE"  # no artifact was produced (run unaffected)
ANALYSIS_STATUS_FAILED = "FAILED"        # generating or storing the artifact raised an error
ANALYSIS_STATUSES = frozenset(
    {
        ANALYSIS_STATUS_COMPLETED,
        ANALYSIS_STATUS_DEGRADED,
        ANALYSIS_STATUS_INVALID,
        ANALYSIS_STATUS_UNAVAILABLE,
        ANALYSIS_STATUS_FAILED,
    }
)
#: Excursion outcomes that do not amount to a plainly verified analysis, so a
#: valid ledger cannot make the analysis ``COMPLETED``. ``FAILED``/``ERROR`` mean
#: verification or the measurement itself failed; ``SOURCE_UNSUPPORTED`` means the
#: feed has no Bid/Ask sides; ``NOT_AVAILABLE`` means no measurement could even be
#: attempted (no closed trade, no execution feed supplied); ``NOT_REQUESTED``
#: means the run records no execution-dataset SHA-256, so provenance cannot be
#: verified. ``UNVERIFIED`` means the source was verified but the observed M15
#: grid or the temporal coverage of the measured trades was not: its values are
#: kept and reported as partial rather than silently accepted or discarded.
_DEGRADING_EXCURSION_OUTCOMES = frozenset(
    {"FAILED", "ERROR", "SOURCE_UNSUPPORTED", "NOT_AVAILABLE", "NOT_REQUESTED", "UNVERIFIED"}
)


def classify_analysis_status(
    document: Mapping[str, Any] | None,
    *,
    written: bool,
    error: str | None,
    partial_run: bool = False,
) -> str:
    """Outcome of the *analysis*, from the artifact it produced.

    ``INVALID`` takes precedence over ``DEGRADED``: an untrustworthy Event Ledger
    must never be presented as merely partial. ``written`` and ``error`` describe
    the artifact's availability, so a generation failure can never look like a
    successful analysis.

    ``COMPLETED`` therefore needs a valid ledger *and* MAE/MFE that were actually
    verified. Any outcome in :data:`_DEGRADING_EXCURSION_OUTCOMES` - including a
    run where the measurement was never requested or never attempted - makes the
    analysis ``DEGRADED``, so an unmeasured analysis is never labelled complete.
    """
    if not written or document is None:
        return ANALYSIS_STATUS_FAILED if error else ANALYSIS_STATUS_UNAVAILABLE
    integrity = document.get("event_ledger_integrity")
    integrity = integrity if isinstance(integrity, Mapping) else {}
    if not integrity.get("valid"):
        return ANALYSIS_STATUS_INVALID
    excursion = document.get("excursion_analysis")
    excursion = excursion if isinstance(excursion, Mapping) else {}
    outcome = str(excursion.get("verification_outcome") or "")
    if partial_run or outcome in _DEGRADING_EXCURSION_OUTCOMES:
        return ANALYSIS_STATUS_DEGRADED
    return ANALYSIS_STATUS_COMPLETED


def analysis_warnings(
    document: Mapping[str, Any] | None, status: str
) -> list[str]:
    """Operator-facing reasons why the analysis is not plainly complete."""
    if status == ANALYSIS_STATUS_COMPLETED or document is None:
        return []
    warnings: list[str] = []
    integrity = document.get("event_ledger_integrity")
    integrity = integrity if isinstance(integrity, Mapping) else {}
    if not integrity.get("valid"):
        detail = "; ".join(str(item) for item in (integrity.get("errors") or []))
        warnings.append(
            f"event ledger {integrity.get('integrity_status') or 'INVALID'}"
            + (f": {detail}" if detail else "")
        )
    excursion = document.get("excursion_analysis")
    excursion = excursion if isinstance(excursion, Mapping) else {}
    outcome = str(excursion.get("verification_outcome") or "")
    if outcome in _DEGRADING_EXCURSION_OUTCOMES:
        # Prefer the analyzer's own sentences: they name the actual limitation and
        # are shared with the JSON artifact, so the UI cannot describe the same
        # analysis differently. Otherwise name the outcome itself, so "not
        # requested" (no recorded provenance) is never confused with "unsupported"
        # or "failed".
        detailed = [
            str(item)
            for item in (excursion.get("verification_warnings") or ())
            if str(item).strip()
        ]
        if detailed:
            warnings.extend(detailed)
        else:
            warnings.append(
                f"MAE/MFE not measured ({outcome}: {excursion.get('status') or outcome})"
                + (f": {excursion.get('reason')}" if excursion.get("reason") else "")
            )
    return warnings


def analysis_block(
    document: Mapping[str, Any] | None,
    *,
    written: bool,
    error: str | None,
    partial_run: bool = False,
) -> dict[str, Any]:
    """The ``advanced_trade_analysis`` block stored in a run report."""
    status = classify_analysis_status(
        document, written=written, error=error, partial_run=partial_run
    )
    integrity = (document or {}).get("event_ledger_integrity") if document else None
    integrity = integrity if isinstance(integrity, Mapping) else {}
    return {
        "status": status,
        "filename": TRADE_ANALYSIS_FILENAME if written else None,
        "analysis_version": (document or {}).get("analysis_version") if written else None,
        "strategy_feedback_enabled": False,
        "partial_run": bool(partial_run),
        "ledger_integrity_status": integrity.get("integrity_status"),
        "ledger_valid": bool(integrity.get("valid")),
        "warnings": analysis_warnings(document, status),
        "error": error,
    }


#: Bound on remembered client tokens (duplicate-submission memory).
MAX_REMEMBERED_TOKENS = 100


# ---------------------------------------------------------------------------
# Errors
# ---------------------------------------------------------------------------


class RunnerError(Exception):
    """Base class for runner failures the API turns into a 4xx response."""


class RunnerValidationError(RunnerError):
    """The submitted configuration is invalid; ``errors`` maps field -> message."""

    def __init__(self, errors: Mapping[str, str], message: str = "invalid run configuration"):
        super().__init__(message)
        self.errors = dict(errors)
        self.message = message


class RunnerBusyError(RunnerError):
    """A run is already active; only one backtest may execute at a time."""

    def __init__(self, active_run_id: str | None = None) -> None:
        super().__init__("a backtest is already running")
        self.active_run_id = active_run_id


class RunnerConfigError(RunnerError):
    """The project configuration or the dataset catalog could not be read."""


# ---------------------------------------------------------------------------
# Engine adapter (the only place the runner touches the engine)
# ---------------------------------------------------------------------------


def open_replay_feed(path: Path) -> CsvReplayFeed:
    """Open the single-pass replay feed; no row is read until the replay runs."""
    return CsvReplayFeed(path)


def passthrough_prepare(feed: Any, settings: Any) -> Any:
    """Monthly/Weekly levels are now built incrementally *during* the replay.

    Nothing is pre-aggregated, so the "preparing levels" stage returns the feed
    unchanged.  The hook is kept because it is part of the runner's injected
    engine surface.
    """
    return feed


@dataclass(frozen=True)
class EngineAdapter:
    """The engine entry points the runner uses, injectable for tests."""

    load_settings: Callable[..., Any] = load_settings
    load_candles: Callable[[Path], Any] = open_replay_feed
    prepare: Callable[..., Any] = passthrough_prepare
    run: Callable[..., Any] = run_simulation
    write_trades: Callable[..., Any] = write_trades_csv
    write_equity: Callable[..., Any] = write_equity_csv


DEFAULT_ENGINE = EngineAdapter()


# ---------------------------------------------------------------------------
# Datasets
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class DatasetInfo:
    """What can be known about a dataset without loading all of it."""

    name: str
    bars: int
    first_timestamp: str | None
    last_timestamp: str | None
    price_series: str
    timezone: str
    columns: int
    timeframe: str | None = None

    def to_dict(self, display_timezone: str = "Asia/Tehran") -> dict[str, Any]:
        first_local = (
            format_user_datetime(self.first_timestamp, display_timezone)[:10]
            if self.first_timestamp else None
        )
        last_local = (
            format_user_datetime(self.last_timestamp, display_timezone)[:10]
            if self.last_timestamp else None
        )
        return {
            "name": self.name,
            "bars": self.bars,
            "first_timestamp": self.first_timestamp,
            "last_timestamp": self.last_timestamp,
            "first_date": first_local,
            "last_date": last_local,
            "price_series": self.price_series,
            "timezone": f"UTC source; displayed in {display_timezone}",
            "columns": self.columns,
            "timeframe": self.timeframe,
        }


def _parse_stamp(line: str) -> str | None:
    try:
        raw = line.split(",", 1)[0].strip()
        moment = datetime.fromisoformat(raw)
    except (ValueError, IndexError):
        return None
    if moment.tzinfo is not None:
        moment = moment.replace(tzinfo=None) - moment.tzinfo.utcoffset(moment)
    return moment.strftime("%Y-%m-%d %H:%M:%S")


def scan_dataset(path: Path) -> DatasetInfo | None:
    """Describe a CSV feed, or ``None`` when it is not a Bid/Ask 12-column feed.

    Only the configured Bid/Ask format is supported: the older single-price
    M5/H1 files are deliberately not offered by the UI.
    """
    try:
        with path.open("r", encoding="utf-8", newline="") as handle:
            header = handle.readline().strip()
            fields = header.split(",")
            if not header.startswith("timestamp,") or len(fields) != 12:
                return None
            bars = 0
            first_line: str | None = None
            last_line: str | None = None
            sample_stamps: list[datetime] = []
            for raw in handle:
                line = raw.strip()
                if not line:
                    continue
                bars += 1
                if first_line is None:
                    first_line = line
                if len(sample_stamps) < 2:
                    stamp = _parse_stamp(line)
                    if stamp:
                        sample_stamps.append(datetime.fromisoformat(stamp))
                last_line = line
    except OSError:
        return None
    if bars == 0 or first_line is None or last_line is None:
        return None
    timeframe = None
    if len(sample_stamps) >= 2:
        seconds = int((sample_stamps[1] - sample_stamps[0]).total_seconds())
        timeframe = {
            900: "M15",
            14400: "H4",
            3600: "H1",
            300: "M5",
            604800: "W1",
        }.get(seconds)
        if seconds > 2_000_000:
            timeframe = "MN1"
    # A conventional *_15m.csv filename is an explicit M15 declaration.
    # This also supports small synthetic test feeds whose timestamp spacing
    # intentionally does not model real market sessions. For real datasets,
    # measured cadence remains authoritative except for that named fixture
    # convention. Native W1/MN1 and inactive H4 files are never offered as
    # execution feeds.
    if timeframe is None and path.stem.lower().endswith(("_15m", "-15m")):
        timeframe = "M15"
    return DatasetInfo(
        name=path.name,
        bars=bars,
        first_timestamp=_parse_stamp(first_line),
        last_timestamp=_parse_stamp(last_line),
        price_series="bid/ask",
        timezone="UTC source; displayed in Asia/Tehran",
        columns=12,
        timeframe=timeframe,
    )


# ---------------------------------------------------------------------------
# Validation result
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class PreparedRun:
    """A fully validated run request plus the per-run settings object."""

    request: dict[str, Any]
    settings: Settings
    dataset: DatasetInfo
    start: datetime
    end: datetime

    def dataset_path(self, root: str | Path) -> Path:
        """The dataset file, refusing anything outside the project root."""
        return prepare_dataset_path(Path(root), self.dataset.name)

    def review(self) -> dict[str, Any]:
        """Everything the confirmation screen needs, from the real settings."""
        orders = self.settings.orders
        strategy = self.settings.strategy
        return {
            "dataset": self.dataset.to_dict(self.settings.data.display_timezone),
            "start": format_user_datetime(self.start, self.settings.data.display_timezone),
            "end": format_user_datetime(self.end, self.settings.data.display_timezone),
            "display_timezone": self.settings.data.display_timezone,
            "stop_loss_dollars": round(orders.stop_loss_pips * PIP_VALUE, 2),
            "take_profit_dollars": round(orders.take_profit_pips * PIP_VALUE, 2),
            "stop_loss_pips": orders.stop_loss_pips,
            "take_profit_pips": orders.take_profit_pips,
            "confluence_tolerance_pips": strategy.confluence_tolerance_pips,
            "confluence_entry_reference": strategy.confluence_entry_reference,
            "line_credit_ownership": strategy.line_credit_ownership,
            "lot_size": orders.lot_size,
            "max_pending_orders": orders.max_pending_orders,
            "max_open_positions": orders.max_open_positions,
            "spread_price": self.settings.costs.spread_price,
            "commission_per_lot": self.settings.costs.commission_per_lot,
            "slippage_price": self.settings.costs.slippage_price,
            "swap_modelled": self.settings.costs.modelled()["swap"],
            "session_close": {
                "enabled": self.settings.execution.eod_close_enabled,
                "timezone": self.settings.execution.broker_server_timezone,
                "close_time": self.settings.execution.broker_server_close_time,
                "buffer_minutes": self.settings.execution.eod_close_buffer_minutes,
                "close_days": list(self.settings.execution.eod_close_days),
                "simulation_only": "not broker-verified" in self.settings.backtest.overnight_rule_reason.lower(),
            },
            "initial_balance": self.settings.account.initial_balance,
            "contract_size_oz_per_lot": self.settings.account.contract_size,
            "leverage": self.settings.account.leverage,
            "margin_simulation": "NOT_MODELLED",
            "broker_profile": dict(self.request.get("broker_profile") or {}),
            "broker_profile_status": "HYPOTHETICAL_NOT_BROKER_VERIFIED",
            "research_governance": dict(self.request.get("research_governance") or {}),
            "experimental": True,
            "request": dict(self.request),
        }


# ---------------------------------------------------------------------------
# Job state
# ---------------------------------------------------------------------------


@dataclass
class RunJob:
    run_id: str
    token: str | None
    prepared: PreparedRun
    event_ledger: EventLedgerWriter | None = None
    started_monotonic: float = field(default_factory=time.monotonic)
    stage: str = STAGE_QUEUED
    finished_monotonic: float | None = None
    failure: str | None = None
    thread: threading.Thread | None = None

    @property
    def active(self) -> bool:
        return self.finished_monotonic is None

    def snapshot(self) -> dict[str, Any]:
        elapsed_end = self.finished_monotonic or time.monotonic()
        return {
            "run_id": self.run_id,
            "stage": self.stage,
            "active": self.active,
            "elapsed_seconds": round(elapsed_end - self.started_monotonic, 2),
            "error": self.failure,
        }


# ---------------------------------------------------------------------------
# Runner
# ---------------------------------------------------------------------------


class BacktestRunner:
    """Validate, queue and execute one manual backtest at a time."""

    def __init__(
        self,
        store: RunStore,
        project_root: str | Path,
        *,
        config_path: str | Path | None = None,
        engine: EngineAdapter | None = None,
    ) -> None:
        self.store = store
        self.project_root = Path(project_root).resolve()
        self.config_path = Path(
            config_path or (self.project_root / "config" / "default.yaml")
        )
        self.engine = engine or DEFAULT_ENGINE
        self.broker_profiles = BrokerProfileStore(self.project_root / "state" / "broker_simulation_profile.json")
        # Re-entrant: ``submit`` describes the run it just created while locked.
        self._lock = threading.RLock()
        self._active: RunJob | None = None
        self._tokens: dict[str, str] = {}
        self._dataset_cache: dict[tuple[str, int, int], DatasetInfo] = {}
        self._settings_cache: dict[tuple[str, int, int], Settings] = {}

    # -- configuration ----------------------------------------------------

    def base_settings(self) -> Settings:
        """The project configuration, loaded fresh from disk (never mutated)."""
        try:
            stat = self.config_path.stat()
        except OSError as exc:
            raise RunnerConfigError(
                f"configuration file is not readable: {type(exc).__name__}"
            ) from exc
        key = (str(self.config_path), stat.st_mtime_ns, stat.st_size)
        cached = self._settings_cache.get(key)
        if cached is not None:
            return cached
        try:
            settings = self.engine.load_settings(self.config_path)
        except (ConfigError, OSError, ValueError) as exc:
            raise RunnerConfigError(
                f"configuration could not be loaded: {type(exc).__name__}: {exc}"
            ) from exc
        self._settings_cache = {key: settings}
        return settings

    def get_broker_profile(self) -> dict[str, Any]:
        try:
            return self.broker_profiles.load()
        except ValueError as exc:
            raise RunnerConfigError(str(exc)) from exc

    def save_broker_profile(self, payload: object) -> dict[str, Any]:
        if not isinstance(payload, dict):
            raise RunnerValidationError({"broker_profile": "profile must be a JSON object"})
        try:
            profile = self.broker_profiles.save(payload)
        except (ValueError, OSError) as exc:
            raise RunnerValidationError({"broker_profile": str(exc)}) from exc
        return profile

    # -- session calendar -------------------------------------------------

    def _calendar_from_profile(self) -> tuple[dict[str, Any], SessionCalendar]:
        profile = self.get_broker_profile()
        session = dict(profile.get("session") or {})
        session["enabled"] = True
        try:
            calendar = SessionCalendar.from_profile(session)
        except CalendarError as exc:
            raise RunnerValidationError({"calendar": str(exc)}) from exc
        return profile, calendar

    def calendar_preview(
        self, start: str | None = None, end: str | None = None
    ) -> dict[str, Any]:
        """Every scheduled flatten deadline in a range, with local and UTC time.

        The preview is derived from the saved simulation profile only; it never
        reads prices, so it cannot imply that a broker holiday is verified.
        """
        profile, calendar = self._calendar_from_profile()
        settings = self.base_settings()
        default_start = settings.backtest.development_start
        default_end = settings.backtest.out_of_sample_end
        text_start = start or default_start
        text_end = end or default_end
        try:
            start_dt = datetime.fromisoformat(text_start[:10])
            end_dt = datetime.fromisoformat(text_end[:10])
        except ValueError as exc:
            raise RunnerValidationError(
                {"calendar": "start and end must be ISO dates (YYYY-MM-DD)"}
            ) from exc
        if start_dt > end_dt:
            raise RunnerValidationError({"calendar": "the preview start is after its end"})
        if (end_dt - start_dt).days > 366 * 3:
            raise RunnerValidationError(
                {"calendar": "preview at most three years at a time"}
            )
        deadlines = [
            item.to_dict()
            for item in calendar.deadlines(
                start_dt, end_dt.replace(hour=23, minute=59, second=59)
            )
        ]
        closed = [
            {"date": day.isoformat(), "description": calendar.status_for(day).description}
            for day in (
                start_dt.date() + timedelta(days=offset)
                for offset in range((end_dt.date() - start_dt.date()).days + 1)
            )
            if not calendar.is_trading_day(day)
        ]
        return {
            "profile_name": profile.get("profile_name"),
            "calendar": calendar.describe(),
            "warnings": calendar.warnings(),
            "fingerprint": calendar.fingerprint(),
            "start": text_start[:10],
            "end": text_end[:10],
            "deadlines": deadlines,
            "deadline_count": len(deadlines),
            "regular_count": sum(1 for d in deadlines if d["status"] == "REGULAR"),
            "early_close_count": sum(1 for d in deadlines if d["status"] == "EARLY_CLOSE"),
            "closed_dates": closed[:400],
            "closed_date_count": len(closed),
            "label": "SIMULATED / NOT VERIFIED AGAINST A REAL BROKER",
        }

    def calendar_csv_export(self) -> str:
        """Calendar overrides as CSV (holidays and early closes, one row each)."""
        profile = self.get_broker_profile()
        calendar = profile.get("session", {}).get("calendar") or {}
        lines = [
            "date,status,close_time,buffer_minutes,description,source,confirmed"
        ]
        for entry in calendar.get("holidays") or []:
            lines.append(
                f"{entry['date']},CLOSED,,,{_csv_cell(entry.get('description'))},"
                f"{_csv_cell(entry.get('source'))},{str(bool(entry.get('confirmed'))).lower()}"
            )
        for entry in calendar.get("early_closes") or []:
            lines.append(
                f"{entry['date']},EARLY_CLOSE,{entry.get('close_time') or ''},"
                f"{entry.get('buffer_minutes') or ''},"
                f"{_csv_cell(entry.get('description'))},"
                f"{_csv_cell(entry.get('source'))},{str(bool(entry.get('confirmed'))).lower()}"
            )
        return "\n".join(lines) + "\n"

    def calendar_csv_import(self, text: str) -> dict[str, Any]:
        """Parse a calendar CSV into override entries (nothing is saved here)."""
        if not isinstance(text, str) or not text.strip():
            raise RunnerValidationError({"csv": "the pasted CSV is empty"})
        holidays: list[dict[str, Any]] = []
        early_closes: list[dict[str, Any]] = []
        errors: list[str] = []
        for number, raw in enumerate(text.splitlines(), start=1):
            line = raw.strip()
            if not line or line.startswith("#"):
                continue
            cells = [cell.strip() for cell in line.split(",")]
            if number == 1 and cells[0].lower() == "date":
                continue
            if len(cells) < 2:
                errors.append(f"line {number}: expected date,status")
                continue
            day, status = cells[0], cells[1].upper().replace(" ", "_")
            if status in {"CLOSED", "HOLIDAY", "CLOSURE"}:
                holidays.append(
                    {
                        "date": day,
                        "description": cells[4] if len(cells) > 4 and cells[4] else "Imported closure",
                        "source": "csv_import",
                        "confirmed": (cells[6].lower() == "true") if len(cells) > 6 else False,
                    }
                )
            elif status in {"EARLY_CLOSE", "EARLY"}:
                clock = cells[2] if len(cells) > 2 and cells[2] else ""
                buffer = cells[3] if len(cells) > 3 and cells[3] else ""
                early_closes.append(
                    {
                        "date": day,
                        "close_time": clock,
                        "buffer_minutes": int(buffer) if buffer.isdigit() else None,
                        "description": cells[4] if len(cells) > 4 and cells[4] else "Imported early close",
                        "source": "csv_import",
                        "confirmed": (cells[6].lower() == "true") if len(cells) > 6 else False,
                    }
                )
            else:
                errors.append(f"line {number}: unknown status {cells[1]!r}")
        return {
            "holidays": holidays,
            "early_closes": early_closes,
            "errors": errors,
            "count": len(holidays) + len(early_closes),
        }

    def datasets(self) -> list[DatasetInfo]:
        """M15 Bid/Ask execution feeds in the root or data/ directory.

        Native MN1/W1 files are strategy reference sources, not selectable
        execution datasets. H4 and other inactive timeframes are excluded.
        """
        found: list[DatasetInfo] = []
        try:
            candidates = sorted({
                *self.project_root.glob("*.csv"),
                *(self.project_root / "data").glob("*.csv"),
            })
        except OSError as exc:  # pragma: no cover - defensive
            raise RunnerConfigError(f"could not list datasets: {exc}") from exc
        for path in candidates:
            try:
                stat = path.stat()
            except OSError:
                continue
            key = (str(path), stat.st_mtime_ns, stat.st_size)
            info = self._dataset_cache.get(key)
            if info is None:
                info = scan_dataset(path)
                if info is not None:
                    self._dataset_cache = {**self._dataset_cache, key: info}
            if info is not None and info.timeframe == "M15":
                found.append(
                    replace(
                        info,
                        name=path.relative_to(self.project_root).as_posix(),
                    )
                )
        return found

    def configured_dataset_name(self) -> str | None:
        try:
            return self.base_settings().data.base_csv
        except RunnerConfigError:
            return None

    def bootstrap(self) -> dict[str, Any]:
        """Everything the configuration screen needs to render itself."""
        settings = self.base_settings()
        datasets = [
            info.to_dict(settings.data.display_timezone) for info in self.datasets()
        ]
        primary = settings.data.base_csv
        return {
            "datasets": datasets,
            "primary_dataset": primary,
            "pip_value": PIP_VALUE,
            "stop_loss": {
                "pips": settings.orders.stop_loss_pips,
                "dollars": round(settings.orders.stop_loss_pips * PIP_VALUE, 2),
            },
            "take_profit": {
                "pips": settings.orders.take_profit_pips,
                "dollars": round(settings.orders.take_profit_pips * PIP_VALUE, 2),
            },
            "confluence": {
                "confluence_tolerance_pips": settings.strategy.confluence_tolerance_pips,
                "confluence_entry_reference": settings.strategy.confluence_entry_reference,
                "line_credit_ownership": settings.strategy.line_credit_ownership,
            },
            "periods": settings.backtest.to_dict(),
            "instrument": settings.instrument,
            "display_timezone": settings.data.display_timezone,
            "period_level_sources": {
                "monthly": settings.data.monthly_levels_csv,
                "weekly": settings.data.weekly_levels_csv,
                "price_side": "BID",
                "source_timestamps": "UTC",
            },
            "broker_profile": self.get_broker_profile(),
            "oos_exposure_count": len(read_oos_exposures(self.project_root / "state" / "oos_exposure.jsonl")),
            "account": {
                "initial_balance": settings.account.initial_balance,
                "lot_size": settings.orders.lot_size,
            },
            "costs": {
                "spread_price": settings.costs.spread_price,
                "commission_modelled": settings.costs.commission_per_lot is not None,
                "slippage_modelled": settings.costs.slippage_price is not None,
                "swap_modelled": settings.costs.modelled()["swap"],
            },
            "busy": self.active_snapshot(),
        }

    # -- validation -------------------------------------------------------

    def validate(self, payload: object) -> PreparedRun:
        """Validate a request and build its isolated ``Settings`` object."""
        if not isinstance(payload, Mapping):
            raise RunnerValidationError({"payload": "request body must be a JSON object"})
        errors: dict[str, str] = {}
        unknown = sorted(set(payload) - PAYLOAD_KEYS)
        if unknown:
            errors["payload"] = f"unknown fields: {', '.join(unknown)}"

        catalog = {info.name: info for info in self.datasets()}
        dataset_name = payload.get("dataset")
        dataset: DatasetInfo | None = None
        if not isinstance(dataset_name, str) or not dataset_name:
            errors["dataset"] = "select a dataset"
        elif dataset_name not in catalog:
            errors["dataset"] = (
                f"{dataset_name!r} is not an available Bid/Ask dataset in this project"
            )
        else:
            dataset = catalog[dataset_name]

        base_timezone_settings = self.base_settings()
        display_timezone = base_timezone_settings.data.display_timezone
        start_dt = self._parse_bound(
            payload.get("start"),
            "start",
            errors,
            display_timezone,
            end_of_day=False,
        )
        end_dt = self._parse_bound(
            payload.get("end"),
            "end",
            errors,
            display_timezone,
            end_of_day=True,
        )
        if start_dt is not None and end_dt is not None:
            if start_dt > end_dt:
                errors["end"] = "the end date must not be before the start date"
            elif dataset is not None and dataset.first_timestamp and dataset.last_timestamp:
                first = datetime.fromisoformat(dataset.first_timestamp)
                last = datetime.fromisoformat(dataset.last_timestamp)
                if end_dt < first or start_dt > last:
                    errors["start"] = (
                        f"the requested range does not overlap the dataset "
                        f"({dataset.first_timestamp[:10]} .. {dataset.last_timestamp[:10]})"
                    )

        stop_loss = self._parse_money(payload.get("stop_loss"), "stop_loss", errors)
        take_profit = self._parse_money(payload.get("take_profit"), "take_profit", errors)
        tolerance = self._parse_number(
            payload.get("confluence_tolerance_pips"),
            "confluence_tolerance_pips",
            errors,
            maximum=MAX_TOLERANCE_PIPS,
        )
        # Entry reference and credit ownership are now automatic; any legacy
        # values supplied by an old client are accepted but ignored.
        reference = payload.get("confluence_entry_reference")
        if reference is not None and reference != "" and reference not in ALLOWED_REFERENCES:
            errors["confluence_entry_reference"] = (
                f"must be one of {', '.join(ALLOWED_REFERENCES)}"
            )
        ownership = payload.get("line_credit_ownership")
        if ownership is not None and ownership != "" and ownership not in ALLOWED_OWNERSHIPS:
            errors["line_credit_ownership"] = (
                f"must be one of {', '.join(ALLOWED_OWNERSHIPS)}"
            )

        label = payload.get("label", "")
        if label is None:
            label = ""
        if not isinstance(label, str):
            errors["label"] = "label must be text"
        elif len(label) > MAX_LABEL_LENGTH:
            errors["label"] = f"label must be at most {MAX_LABEL_LENGTH} characters"
        token = payload.get("client_token")
        if token is not None:
            if not isinstance(token, str) or not token:
                errors["client_token"] = "client_token must be a non-empty string"
            elif len(token) > MAX_TOKEN_LENGTH:
                errors["client_token"] = (
                    f"client_token must be at most {MAX_TOKEN_LENGTH} characters"
                )

        if errors:
            raise RunnerValidationError(errors)
        assert dataset is not None and start_dt is not None and end_dt is not None
        assert stop_loss is not None and take_profit is not None and tolerance is not None

        stop_loss_pips = round(stop_loss / PIP_VALUE, 6)
        take_profit_pips = round(take_profit / PIP_VALUE, 6)
        try:
            base = base_timezone_settings
            broker_profile = self.broker_profiles.load()
            settings = apply_broker_profile(base, broker_profile)
            settings = settings.with_overrides(
                confluence_tolerance_pips=tolerance,
            )
            # The selected M15 feed is the execution dataset for this run.
            # Record that exact relative path in the isolated Settings object;
            # Monthly/Weekly sources remain separate and unchanged.
            settings = replace(
                settings,
                data=replace(settings.data, base_csv=dataset.name),
                orders=replace(
                    settings.orders,
                    stop_loss_pips=stop_loss_pips,
                    take_profit_pips=take_profit_pips,
                ),
            )
            settings = validate_settings(settings)
        except (ConfigError, ValueError) as exc:
            raise RunnerValidationError(
                {"settings": f"the configuration was rejected: {type(exc).__name__}: {exc}"}
            ) from exc

        oos_start, oos_end = settings.backtest.bounds(
            "out_of_sample", settings.data.display_timezone
        )
        run_end = end_dt
        oos_overlap = start_dt <= oos_end and run_end >= oos_start
        exposure_path = self.project_root / "state" / "oos_exposure.jsonl"
        try:
            prior_oos_exposures = len(read_oos_exposures(exposure_path))
        except (OSError, ValueError):
            prior_oos_exposures = None

        request = {
            "dataset": dataset.name,
            "start": format_user_datetime(start_dt, display_timezone),
            "end": format_user_datetime(end_dt, display_timezone),
            "stop_loss": stop_loss,
            "take_profit": take_profit,
            "stop_loss_pips": stop_loss_pips,
            "take_profit_pips": take_profit_pips,
            "confluence_tolerance_pips": tolerance,
            "confluence_entry_reference": None,
            "line_credit_ownership": None,
            "label": label,
            "source": "manual-ui",
            "experimental": True,
            "pip_value": PIP_VALUE,
            "broker_profile": broker_profile,
            "research_governance": {
                "overlaps_official_oos": oos_overlap,
                "official_oos_start": oos_start.strftime("%Y-%m-%d"),
                "official_oos_end": oos_end.strftime("%Y-%m-%d"),
                "prior_exposure_count": prior_oos_exposures,
                "classification": "manual_range_overlaps_oos" if oos_overlap else "outside_oos",
                "warning": (
                    "This manual date range overlaps configured OOS data. Repeated inspection or parameter changes based on these results can compromise independent OOS evidence."
                    if oos_overlap else None
                ),
            },
        }
        # Immutable run provenance: hashes identify the exact dataset, source
        # tree and effective settings used by this run. The UI metadata keeps
        # historical records readable while new runs become reproducible.
        dataset_file = prepare_dataset_path(self.project_root, dataset.name)
        calendar = build_calendar(settings.execution)
        monthly_source = settings.monthly_levels_path()
        weekly_source = settings.weekly_levels_path()
        period_source_provenance: dict[str, Any]
        if monthly_source is not None and weekly_source is not None:
            for source_label, source_path in (
                ("monthly", monthly_source), ("weekly", weekly_source)
            ):
                if not source_path.is_file():
                    raise RunnerValidationError(
                        {"period_level_sources": f"{source_label} source file does not exist: {source_path}"}
                    )
            period_source_provenance = {
                "mode": "native_timeframe_files",
                "monthly": {
                    "path": str(monthly_source.relative_to(self.project_root))
                    if monthly_source.is_relative_to(self.project_root) else str(monthly_source),
                    "sha256": _sha256_file(monthly_source),
                },
                "weekly": {
                    "path": str(weekly_source.relative_to(self.project_root))
                    if weekly_source.is_relative_to(self.project_root) else str(weekly_source),
                    "sha256": _sha256_file(weekly_source),
                },
            }
        else:
            period_source_provenance = {
                "mode": "legacy_in_memory_compatibility",
                "warning": "native 1M/1W source files are not configured",
            }
        request["provenance"] = {
            **VERSIONS,
            "dataset_sha256": _sha256_file(dataset_file),
            "dataset_name": dataset.name,
            "period_level_sources": period_source_provenance,
            "dataset_range": {
                "first_utc": dataset.first_timestamp,
                "last_utc": dataset.last_timestamp,
            },
            "requested_window_utc": {
                "start": start_dt.isoformat(sep=" "),
                "end": end_dt.isoformat(sep=" "),
            },
            "source_sha256": _source_tree_sha256(self.project_root / "src" / "xauusd_bot"),
            "effective_settings_sha256": hashlib.sha256(
                json.dumps(settings.to_dict(), sort_keys=True, separators=(",", ":")).encode("utf-8")
            ).hexdigest(),
            "broker_profile_sha256": hashlib.sha256(
                json.dumps(broker_profile, sort_keys=True, separators=(",", ":")).encode("utf-8")
            ).hexdigest(),
            "broker_profile_schema_version": broker_profile.get("schema_version"),
            "session_calendar_sha256": calendar.fingerprint() if calendar else None,
            "engine_mode": "streaming_csv_replay",
            "streaming_feed": "CsvReplayFeed",
            "entry_candle_policy": "conservative_no_entry_candle_tp",
            "event_ordering": "bar_open_then_intrabar_execution_then_bar_close",
            "experimental": True,
            "oos_overlap": oos_overlap,
            "run_kind": "manual_full_range" if not oos_overlap else "manual_range_overlap_oos",
            "effective_settings": settings.to_dict(),
            "session_calendar": calendar.describe() if calendar else None,
            "cost_model": settings.costs.modelled(),
        }
        if token is not None:
            request["client_token"] = token
        return PreparedRun(
            request=request,
            settings=settings,
            dataset=dataset,
            start=start_dt,
            end=end_dt,
        )

    # -- execution --------------------------------------------------------

    def submit(self, payload: object) -> dict[str, Any]:
        """Validate, create the run and start it on a worker thread.

        Never launches anything on its own: this is only reachable from
        ``POST /api/runs``, i.e. from an explicit user action.
        """
        prepared = self.validate(payload)
        token = prepared.request.get("client_token")

        with self._lock:
            if self._active is not None and self._active.active:
                if token and self._active.token == token:
                    return self._describe(self._active.run_id)
                raise RunnerBusyError(self._active.run_id)
            if token and token in self._tokens:
                existing = self._tokens[token]
                if self._run_exists(existing):
                    return self._describe(existing)

            record = self.store.create_run(
                source="manual-ui",
                experimental=True,
                request=prepared.request,
                effective_settings=prepared.settings.to_dict(),
                dataset=prepared.dataset.to_dict(prepared.settings.data.display_timezone),
                date_range={
                    "start": prepared.request["start"],
                    "end": prepared.request["end"],
                },
                summary={"complete": False, "status": "CREATED", "trades_complete": False},
            )
            event_ledger = EventLedgerWriter(
                record.directory / EVENTS_FILENAME,
                run_id=record.run_id,
                instrument=prepared.settings.instrument,
            )
            event_ledger.emit(
                "RUN_QUEUED",
                source_system="runner",
                payload={"source": "manual-ui", "experimental": True},
            )
            self.store.update_run_meta(
                record.run_id,
                {"status": "QUEUED", "artifacts": {"events": EVENTS_FILENAME}},
            )
            governance = prepared.request.get("research_governance") or {}
            if governance.get("overlaps_official_oos"):
                try:
                    exposure = append_oos_exposure(
                        self.project_root / "state" / "oos_exposure.jsonl",
                        source="webui-manual-range",
                        run_id=record.run_id,
                        period="manual_range_overlap",
                        start=prepared.request["start"],
                        end=prepared.request["end"],
                        dataset_path=prepared.dataset_path(self.project_root),
                        effective_settings=prepared.settings.to_dict(),
                        source_root=self.project_root / "src" / "xauusd_bot",
                        metadata={
                            "label": prepared.request.get("label"),
                            "classification": governance.get("classification"),
                            "display_timezone": prepared.settings.data.display_timezone,
                            "time_basis": "display_timezone_with_offset",
                        },
                    )
                    self.store.update_run_meta(record.run_id, {"oos_exposure": exposure})
                except (OSError, ValueError) as exc:
                    self.store.update_run_meta(record.run_id, {"oos_exposure_error": str(exc)})

            job = RunJob(
                run_id=record.run_id,
                token=token,
                prepared=prepared,
                event_ledger=event_ledger,
            )
            self._active = job
            if token:
                self._tokens[token] = record.run_id
                if len(self._tokens) > MAX_REMEMBERED_TOKENS:
                    for key in list(self._tokens)[: len(self._tokens) - MAX_REMEMBERED_TOKENS]:
                        del self._tokens[key]
            thread = threading.Thread(
                target=self._execute,
                args=(job,),
                name=f"backtest-{record.run_id}",
                daemon=True,
            )
            job.thread = thread
            thread.start()

        return self._describe(job.run_id)

    def active_snapshot(self) -> dict[str, Any] | None:
        with self._lock:
            job = self._active
            return None if job is None or not job.active else job.snapshot()

    def active_run_id(self) -> str | None:
        snapshot = self.active_snapshot()
        return None if snapshot is None else str(snapshot["run_id"])

    def wait_for_idle(self, timeout: float | None = None) -> bool:
        """Block until the active job finished (used by tests and shutdown)."""
        deadline = None if timeout is None else time.monotonic() + timeout
        while True:
            with self._lock:
                job = self._active
            if job is None or not job.active:
                return True
            if deadline is not None and time.monotonic() > deadline:
                return False
            if job.thread is not None:
                job.thread.join(timeout=0.05)
            else:  # pragma: no cover - defensive
                time.sleep(0.01)

    def recover_interrupted(self) -> list[str]:
        """Mark runs left QUEUED/RUNNING by a previous process as ABANDONED.

        A restart must never leave a run looking completed: the worker that was
        executing it no longer exists, so the run is honestly marked incomplete.
        """
        recovered: list[str] = []
        for record in self.store.list_runs():
            meta = record.meta
            if meta is None:
                continue
            if meta.get("status") not in ACTIVE_STATUSES:
                continue
            summary = dict(meta.get("summary") or {})
            summary.update({"complete": False, "status": "ABANDONED", "trades_complete": False})
            try:
                self.store.update_run_meta(
                    record.run_id,
                    {
                        "status": "ABANDONED",
                        "error": (
                            "the server restarted while this run was active; "
                            "the result is incomplete"
                        ),
                        "summary": summary,
                    },
                )
            except (StoreError, RunNotFoundError):  # pragma: no cover - defensive
                continue
            event_path = record.directory / EVENTS_FILENAME
            if event_path.is_file():
                effective = meta.get("effective_settings") or {}
                instrument = effective.get("instrument", "XAUUSD") if isinstance(effective, Mapping) else "XAUUSD"
                try:
                    ledger = EventLedgerWriter.resume(
                        event_path,
                        run_id=record.run_id,
                        instrument=str(instrument),
                    )
                    ledger.finish(
                        "ABANDONED",
                        payload={"reason": "server_restarted_while_run_active"},
                        source_system="runner_recovery",
                    )
                except (EventLedgerError, OSError, ValueError):
                    # The run is still marked ABANDONED. A damaged/incomplete
                    # ledger is left untouched for forensic inspection.
                    pass
            recovered.append(record.run_id)
        return recovered

    # -- worker -----------------------------------------------------------

    def _execute(self, job: RunJob) -> None:
        prepared = job.prepared
        started = time.monotonic()
        try:
            self._set_status(job, "RUNNING")
            job.stage = STAGE_LOADING
            candles = self.engine.load_candles(prepared.dataset_path(self.project_root))
            job.stage = STAGE_PREPARING
            levels = self.engine.prepare(candles, prepared.settings)
            job.stage = STAGE_RUNNING
            if job.event_ledger is not None:
                job.event_ledger.emit(
                    "RUN_STARTED",
                    source_system="runner",
                    payload={
                        "dataset": prepared.dataset.name,
                        "requested_window_utc": {
                            "start": prepared.start.isoformat(sep=" "),
                            "end": prepared.end.isoformat(sep=" "),
                        },
                    },
                )
            run_kwargs = {
                "start": prepared.start,
                "end": prepared.end,
                "prepared": levels,
                "label": str(prepared.request.get("label") or "manual-ui"),
            }
            if job.event_ledger is not None:
                try:
                    parameters = inspect.signature(self.engine.run).parameters
                    accepts_event_sink = "event_sink" in parameters or any(
                        item.kind is inspect.Parameter.VAR_KEYWORD
                        for item in parameters.values()
                    )
                except (TypeError, ValueError):
                    accepts_event_sink = False
                if accepts_event_sink:
                    run_kwargs["event_sink"] = job.event_ledger
            result = self.engine.run(candles, prepared.settings, **run_kwargs)
        except RefreshCancelFailed as exc:
            self._finish_aborted(job, exc, time.monotonic() - started)
            return
        except SessionCloseMissed as exc:
            self._finish_aborted(job, exc, time.monotonic() - started)
            return
        except PendingInvalidationFailed as exc:
            self._finish_aborted(job, exc, time.monotonic() - started)
            return
        except (BacktestError, MarketDataError, ConfigError, StoreError, OSError, ValueError) as exc:
            self._finish_failed(job, exc, time.monotonic() - started)
            return
        except BaseException as exc:  # noqa: BLE001 - never lose a background failure
            traceback.print_exc()
            self._finish_failed(job, exc, time.monotonic() - started)
            return

        job.stage = STAGE_WRITING
        try:
            self._finish_completed(job, result, time.monotonic() - started)
        except (StoreError, OSError, ValueError, TypeError) as exc:
            traceback.print_exc()
            self._finish_failed(job, exc, time.monotonic() - started)

    def _set_status(self, job: RunJob, status: str) -> None:
        try:
            self.store.update_run_meta(job.run_id, {"status": status})
        except StoreError:  # pragma: no cover - metadata already written
            pass

    def _build_advanced_trade_analysis(
        self,
        job: RunJob,
        trades: Sequence[Any],
        *,
        run_status: str,
        expected_execution_sha256: str | None = None,
    ) -> tuple[dict[str, Any] | None, str | None]:
        """Build a post-run report from the finalized Ledger and source M15 data.

        Failures here are intentionally isolated from the completed/aborted
        trade result: analysis is observational and cannot change execution.
        """
        run_directory = self.store.run_directory(job.run_id)
        event_path = run_directory / EVENTS_FILENAME
        try:
            records, integrity = read_event_ledger(
                event_path,
                expected_run_id=job.run_id,
                expected_instrument=job.prepared.settings.instrument,
            )
        except Exception as exc:  # noqa: BLE001 - report the analysis failure, preserve run
            records = []
            integrity = {
                "available": False,
                "valid": False,
                "path": str(event_path),
                "event_count": 0,
                "errors": [f"{type(exc).__name__}: {exc}"],
            }
        try:
            execution_path = job.prepared.dataset_path(self.project_root)
            analyzer = AdvancedTradeAnalysisSystem(
                job.prepared.settings.data.display_timezone
            )
            document = analyzer.analyze(
                trades,
                records,
                run_id=job.run_id,
                run_status=run_status,
                event_ledger_integrity=integrity,
                execution_data_path=execution_path,
                expected_execution_sha256=expected_execution_sha256,
            )
            return document, None
        except Exception as exc:  # noqa: BLE001 - analysis must not fail the trading run
            return None, f"{type(exc).__name__}: {exc}"

    def _finish_completed(self, job: RunJob, result: Any, elapsed: float) -> None:
        prepared = job.prepared
        event_ledger_metadata = self._finish_event_ledger(
            job,
            "COMPLETED",
            payload={
                "trades": len(getattr(result, "trades", []) or []),
                "bars": getattr(result, "bars", None),
            },
        )
        trades = list(getattr(result, "trades", []) or [])
        self._publish_engine_csv(
            job.run_id, TRADES_FILENAME, self.engine.write_trades, trades
        )
        self._publish_engine_csv(
            job.run_id,
            EQUITY_FILENAME,
            self.engine.write_equity,
            list(getattr(result, "equity_curve", []) or []),
        )
        data_sources = getattr(result, "data_sources", {}) or {}
        execution_source = data_sources.get("execution", {}) if isinstance(data_sources, Mapping) else {}
        expected_hash = execution_source.get("sha256") if isinstance(execution_source, Mapping) else None
        analysis_document, analysis_error = self._build_advanced_trade_analysis(
            job, trades, run_status="COMPLETED",
            expected_execution_sha256=str(expected_hash) if expected_hash else None,
        )
        analysis_written = False
        if analysis_document is not None:
            try:
                self.store.write_run_json(
                    job.run_id, TRADE_ANALYSIS_FILENAME, analysis_document
                )
                analysis_written = True
            except (StoreError, OSError, ValueError, TypeError) as exc:
                analysis_error = f"{type(exc).__name__}: {exc}"
        analysis = analysis_block(
            analysis_document, written=analysis_written, error=analysis_error
        )

        report = result.to_dict()
        if event_ledger_metadata is not None:
            report["event_ledger"] = event_ledger_metadata
        report["run_provenance"] = prepared.request.get("provenance")
        report["broker_simulation_profile"] = prepared.request.get("broker_profile")
        report["research_governance"] = prepared.request.get("research_governance")
        report["advanced_trade_analysis"] = analysis
        profile_warnings = list((prepared.request.get("broker_profile") or {}).get("warnings") or [])
        report["warnings"] = list(dict.fromkeys([*(report.get("warnings") or []), *profile_warnings]))
        self.store.write_run_json(job.run_id, REPORT_FILENAME, report)
        summary = summarize_result(result, elapsed=elapsed, status="COMPLETED")
        summary["advanced_trade_analysis_status"] = analysis["status"]
        summary["advanced_trade_analysis_warnings"] = analysis["warnings"]
        artifacts = {
            "report": REPORT_FILENAME,
            "trades": TRADES_FILENAME,
            "equity": EQUITY_FILENAME,
            "events": EVENTS_FILENAME,
        }
        if analysis_written:
            artifacts["trade_analysis"] = TRADE_ANALYSIS_FILENAME
        self.store.update_run_meta(
            job.run_id,
            {
                "status": "COMPLETED",
                "summary": summary,
                "error": None,
                "artifacts": artifacts,
            },
        )
        job.stage = STAGE_DONE
        job.finished_monotonic = time.monotonic()

    def _finish_aborted(self, job: RunJob, exc: BaseException, elapsed: float) -> None:
        partial = getattr(exc, "partial", None)
        trades = list(getattr(partial, "trades", []) or [])
        equity = list(getattr(partial, "equity_curve", []) or [])
        event_ledger_metadata = self._finish_event_ledger(
            job,
            "ABORTED",
            payload={"error_type": type(exc).__name__, "error": str(exc)[:1000], "partial_trades": len(trades)},
        )
        document = build_refresh_failure_report(exc, command="webui")
        if event_ledger_metadata is not None:
            document["event_ledger"] = event_ledger_metadata
        document["run_provenance"] = job.prepared.request.get("provenance")
        document["broker_simulation_profile"] = job.prepared.request.get("broker_profile")
        document["research_governance"] = job.prepared.request.get("research_governance")
        partial_data_sources = getattr(partial, "data_sources", {}) or {}
        partial_execution_source = (
            partial_data_sources.get("execution", {})
            if isinstance(partial_data_sources, Mapping) else {}
        )
        partial_execution_hash = (
            partial_execution_source.get("sha256")
            if isinstance(partial_execution_source, Mapping) else None
        )
        analysis_document, analysis_error = self._build_advanced_trade_analysis(
            job, trades, run_status="ABORTED",
            expected_execution_sha256=(
                str(partial_execution_hash) if partial_execution_hash else None
            ),
        )
        analysis_written = False
        try:
            self._publish_engine_csv(
                job.run_id, TRADES_FILENAME, self.engine.write_trades, trades
            )
            self._publish_engine_csv(
                job.run_id, EQUITY_FILENAME, self.engine.write_equity, equity
            )
            if analysis_document is not None:
                try:
                    self.store.write_run_json(
                        job.run_id, TRADE_ANALYSIS_FILENAME, analysis_document
                    )
                    analysis_written = True
                except (StoreError, OSError, ValueError, TypeError) as analysis_exc:
                    analysis_error = f"{type(analysis_exc).__name__}: {analysis_exc}"
            analysis = analysis_block(
                analysis_document,
                written=analysis_written,
                error=analysis_error,
                partial_run=True,
            )
            document["advanced_trade_analysis"] = analysis
            self.store.write_run_json(job.run_id, REPORT_FILENAME, document)
            details = dict(getattr(exc, "details", {}) or {})
            summary = summarize_partial(
                trades=trades,
                equity=equity,
                details=details,
                elapsed=elapsed,
                status="ABORTED",
            )
            summary["advanced_trade_analysis_status"] = analysis["status"]
            summary["advanced_trade_analysis_warnings"] = analysis["warnings"]
            self.store.update_run_meta(
                job.run_id,
                {
                    "status": "ABORTED",
                    "summary": summary,
                    "error": str(exc)[:2000],
                    "artifacts": {
                        "report": REPORT_FILENAME,
                        "trades": TRADES_FILENAME,
                        "equity": EQUITY_FILENAME,
                        "events": EVENTS_FILENAME,
                        **({"trade_analysis": TRADE_ANALYSIS_FILENAME} if analysis_written else {}),
                    },
                },
            )
        except (StoreError, OSError, ValueError) as save_error:
            traceback.print_exc()
            self._finish_failed(job, save_error, elapsed, note="aborted audit could not be stored")
            return
        job.stage = STAGE_DONE
        job.failure = str(exc)
        job.finished_monotonic = time.monotonic()

    def _finish_failed(
        self, job: RunJob, exc: BaseException, elapsed: float, *, note: str | None = None
    ) -> None:
        message = f"{type(exc).__name__}: {exc}"
        if note:
            message = f"{note}: {message}"
        job.failure = message
        job.stage = STAGE_DONE
        event_ledger_metadata = self._finish_event_ledger(
            job,
            "FAILED",
            payload={"error_type": type(exc).__name__, "error": message[:1000]},
        )
        if event_ledger_metadata and event_ledger_metadata.get("finalization_error"):
            message += "; " + str(event_ledger_metadata["finalization_error"])
            job.failure = message
        try:
            existing_artifacts = {}
            for key, filename in (
                ("report", REPORT_FILENAME),
                ("trades", TRADES_FILENAME),
                ("equity", EQUITY_FILENAME),
                ("events", EVENTS_FILENAME),
            ):
                if (self.store.run_directory(job.run_id) / filename).is_file():
                    existing_artifacts[key] = filename
            self.store.update_run_meta(
                job.run_id,
                {
                    "status": "FAILED",
                    "error": message[:2000],
                    "summary": {
                        "complete": False,
                        "status": "FAILED",
                        "trades_complete": False,
                        "elapsed_seconds": round(elapsed, 2),
                    },
                    "artifacts": existing_artifacts,
                },
            )
        except StoreError:  # pragma: no cover - metadata already written
            traceback.print_exc()
        job.finished_monotonic = time.monotonic()

    def _finish_event_ledger(
        self,
        job: RunJob,
        status: str,
        *,
        payload: Mapping[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        ledger = job.event_ledger
        if ledger is None:
            return None
        try:
            ledger.finish(status, payload=payload, source_system="runner")
            path = ledger.path
            return {
                "filename": EVENTS_FILENAME,
                "schema_version": 1,
                "event_count": ledger.event_count,
                "size_bytes": path.stat().st_size,
                "sha256": _sha256_file(path),
                "append_only": True,
            }
        except (EventLedgerError, OSError, ValueError) as exc:
            # Keep the run outcome visible even if the observability artifact
            # could not be finalized. Never silently pretend the ledger is sound.
            job.failure = (job.failure + "; " if job.failure else "") + f"event ledger finalization failed: {exc}"
            return {
                "filename": EVENTS_FILENAME,
                "schema_version": 1,
                "event_count": ledger.event_count,
                "finalization_error": f"{type(exc).__name__}: {exc}",
                "append_only": True,
            }

    def _publish_engine_csv(
        self,
        run_id: str,
        filename: str,
        writer: Callable[..., Any],
        payload: Sequence[Any],
    ) -> Path | None:
        """Let the engine's own CSV writer format the file, then store it."""
        directory = self.store.run_directory(run_id)
        temp = directory / f".{filename}.{secrets.token_hex(6)}.writetmp"
        try:
            writer(list(payload), temp)
            text = temp.read_text(encoding="utf-8")
        finally:
            try:
                temp.unlink()
            except OSError:
                pass
        return self.store.write_run_csv(run_id, filename, text)

    # -- presentation -----------------------------------------------------

    def _run_exists(self, run_id: str) -> bool:
        try:
            self.store.get_run(run_id)
        except (RunNotFoundError, InvalidRunIdError):
            return False
        return True

    def _describe(self, run_id: str) -> dict[str, Any]:
        """A run as the API presents it: metadata, summary and live stage."""
        record = self.store.get_run(run_id)
        with self._lock:
            job = self._active
            live = (
                job.snapshot()
                if job is not None and job.run_id == run_id and job.active
                else None
            )
        meta = record.meta or {}
        return {
            "run_id": record.run_id,
            "status": record.status,
            "created_at": record.created_at,
            "updated_at": record.updated_at,
            "meta": meta,
            "summary": meta.get("summary"),
            "error": meta.get("error") or record.error,
            "request": meta.get("request"),
            "effective_settings": meta.get("effective_settings"),
            "dataset": meta.get("dataset"),
            "date_range": meta.get("date_range"),
            "artifacts": meta.get("artifacts") or {},
            "has_report": record.has_report,
            "live": live,
        }

    def describe(self, run_id: str) -> dict[str, Any]:
        return self._describe(run_id)

    # -- helpers ----------------------------------------------------------

    @staticmethod
    def _parse_bound(
        value: object,
        field_name: str,
        errors: dict[str, str],
        display_timezone: str = "Asia/Tehran",
        *,
        end_of_day: bool = False,
    ) -> datetime | None:
        if value is None or value == "":
            errors[field_name] = "a date is required (YYYY-MM-DD)"
            return None
        if not isinstance(value, str):
            errors[field_name] = "the date must be text in YYYY-MM-DD form"
            return None
        try:
            return parse_user_datetime(
                value.strip(), display_timezone, end_of_day=end_of_day
            )
        except ValueError:
            errors[field_name] = "the date must be ISO YYYY-MM-DD or an ISO timestamp"
            return None

    @staticmethod
    def _parse_money(
        value: object, field_name: str, errors: dict[str, str]
    ) -> float | None:
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            errors[field_name] = "a positive dollar amount is required"
            return None
        number = float(value)
        if number != number or number in (float("inf"), float("-inf")):
            errors[field_name] = "the amount must be a finite number"
            return None
        if number <= 0:
            errors[field_name] = "the amount must be greater than zero"
            return None
        if number > MAX_MONEY:
            errors[field_name] = f"the amount must not exceed {MAX_MONEY:g}"
            return None
        return round(number, 4)

    @staticmethod
    def _parse_number(
        value: object,
        field_name: str,
        errors: dict[str, str],
        *,
        maximum: float,
    ) -> float | None:
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            errors[field_name] = "a number is required (this setting is unresolved)"
            return None
        number = float(value)
        if number != number or number in (float("inf"), float("-inf")):
            errors[field_name] = "the value must be a finite number"
            return None
        if number <= 0:
            errors[field_name] = "the value must be greater than zero"
            return None
        if number > maximum:
            errors[field_name] = f"the value must not exceed {maximum:g}"
            return None
        return number


# ---------------------------------------------------------------------------
# Summary extraction (presentation only - no metric is recomputed)
# ---------------------------------------------------------------------------


def count_trades_by_side(trades: Sequence[Any]) -> tuple[int, int]:
    """Closed BUY and SELL counts from the engine's closed-trade list only.

    Pending orders, candidates, evaluations and order events are never counted.
    """
    buy = sell = 0
    for trade in trades:
        side = str(getattr(trade, "side", "")).upper()
        if side == "BUY":
            buy += 1
        elif side == "SELL":
            sell += 1
    return buy, sell


def _metric_value(metrics: Mapping[str, Any], key: str) -> Any:
    return metrics.get(key)


def _safe_metrics(result: Any) -> dict[str, Any]:
    raw = getattr(result, "metrics", None)
    return dict(raw) if isinstance(raw, Mapping) else {}


def summarize_result(result: Any, *, elapsed: float, status: str) -> dict[str, Any]:
    """A compact, engine-derived summary for history/compare (no recomputation)."""
    trades = list(getattr(result, "trades", []) or [])
    buy, sell = count_trades_by_side(trades)
    metrics = _safe_metrics(result)
    orders = metrics.get("orders") if isinstance(metrics.get("orders"), Mapping) else {}
    return {
        "complete": True,
        "status": status,
        "trades_complete": True,
        "trades": len(trades),
        "buy_trades": buy,
        "sell_trades": sell,
        "net_profit": _metric_value(metrics, "net_profit"),
        "gross_profit": _metric_value(metrics, "gross_profit"),
        "total_costs": _metric_value(metrics, "total_costs"),
        "win_rate": _metric_value(metrics, "win_rate"),
        "profit_factor": _metric_value(metrics, "profit_factor"),
        "max_drawdown": _metric_value(metrics, "max_drawdown"),
        "orders_placed": (orders or {}).get("placed"),
        "bars": getattr(result, "bars", None),
        "cycles": len(getattr(result, "cycles", []) or []),
        "evaluations": len(getattr(result, "evaluations", []) or []),
        "order_events": len(getattr(result, "order_events", []) or []),
        "performance_valid": bool(getattr(result, "performance_valid", False)),
        "missing_settings": list(getattr(result, "missing_settings", ()) or ()),
        "warnings": [str(item) for item in (getattr(result, "warnings", ()) or ())],
        "elapsed_seconds": round(elapsed, 2),
    }


def summarize_partial(
    *,
    trades: Sequence[Any],
    equity: Sequence[Any],
    details: Mapping[str, Any],
    elapsed: float,
    status: str,
) -> dict[str, Any]:
    """Summary for an ABORTED run: counts from the partial closed trades only."""
    buy, sell = count_trades_by_side(trades)
    warnings = [
        "This run was aborted by a failed level refresh: no metrics were computed "
        "and the figures are incomplete.",
    ]
    reason = details.get("reason")
    if reason:
        warnings.append(f"Refresh failure reason: {reason}")
    return {
        "complete": False,
        "status": status,
        "trades_complete": False,
        "trades": len(trades),
        "buy_trades": buy,
        "sell_trades": sell,
        "net_profit": None,
        "gross_profit": None,
        "total_costs": None,
        "win_rate": None,
        "profit_factor": None,
        "max_drawdown": None,
        "orders_placed": None,
        "bars": details.get("bars_processed"),
        "bars_requested": details.get("requested_bars"),
        "last_processed_bar": details.get("last_processed_bar"),
        "aborted_at": details.get("time"),
        "cycles": None,
        "evaluations": None,
        "order_events": None,
        "performance_valid": False,
        "equity_points": len(equity),
        "warnings": warnings,
        "elapsed_seconds": round(elapsed, 2),
    }


def _csv_cell(value: object) -> str:
    text = "" if value is None else str(value)
    if any(character in text for character in ',"\n'):
        return '"' + text.replace('"', '""') + '"'
    return text


def prepare_dataset_path(root: Path, name: str) -> Path:
    """Resolve a catalog-relative path, refusing anything outside ``root``."""
    base = root.resolve()
    candidate = (base / name).resolve()
    try:
        candidate.relative_to(base)
    except ValueError as exc:
        raise RunnerValidationError(
            {"dataset": "the dataset must live inside the project directory"}
        ) from exc
    return candidate
