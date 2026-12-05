"""Localhost-only HTTP server and JSON API for the manual backtest control panel.

Bound to ``127.0.0.1`` by design; the launcher refuses any other host.  The
server is a thin presentation layer over :class:`BacktestRunner` (which owns the
engine call) and :class:`RunStore` (which owns persistence).  It never runs a
backtest by itself: the only code path that starts one is an explicit
``POST /api/runs`` from the user pressing the button.

Security posture for a single-user local tool:

* loopback bind only, and the ``Host`` header must name the loopback origin;
* ``POST`` bodies are capped and must be same-origin when an ``Origin`` is sent;
* run ids are validated by the store, artifact names come from a fixed allowlist,
  and no filesystem path outside ``web_runs/<run_id>/`` can be requested;
* server errors are logged to stderr and answered with a generic JSON error, so
  internals (paths, tracebacks) never reach the browser.
"""

from __future__ import annotations

import argparse
import csv
import io
import json
import sys
import traceback
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping
from urllib.parse import parse_qs, unquote, urlsplit

from .runner import (
    ALLOWED_OWNERSHIPS,
    ALLOWED_REFERENCES,
    BacktestRunner,
    RunnerBusyError,
    RunnerConfigError,
    RunnerValidationError,
)
from .store import (
    EQUITY_FILENAME,
    EVENTS_FILENAME,
    REPORT_FILENAME,
    TRADES_FILENAME,
    TRADE_ANALYSIS_FILENAME,
    ArtifactNotFoundError,
    CorruptedRunError,
    InvalidFilenameError,
    InvalidRunIdError,
    RunNotFoundError,
    RunRecord,
    RunStore,
    StoreError,
)

LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
DEFAULT_PORT = 8765
MAX_BODY_BYTES = 64 * 1024

STATIC_DIR = Path(__file__).resolve().parent / "static"
STATIC_FILES = {
    "index.html": "text/html; charset=utf-8",
    "styles.css": "text/css; charset=utf-8",
    "app.js": "text/javascript; charset=utf-8",
    "favicon.svg": "image/svg+xml",
}
EXPORT_FILES = {
    REPORT_FILENAME: ("application/json", REPORT_FILENAME),
    TRADES_FILENAME: ("text/csv; charset=utf-8", TRADES_FILENAME),
    EQUITY_FILENAME: ("text/csv; charset=utf-8", EQUITY_FILENAME),
    EVENTS_FILENAME: ("application/x-ndjson; charset=utf-8", EVENTS_FILENAME),
    TRADE_ANALYSIS_FILENAME: ("application/json; charset=utf-8", TRADE_ANALYSIS_FILENAME),
}

# ---------------------------------------------------------------------------
# Row shaping
# ---------------------------------------------------------------------------


def _request_value(meta: Mapping[str, Any], key: str) -> Any:
    request = meta.get("request")
    return request.get(key) if isinstance(request, Mapping) else None


def _summary_value(meta: Mapping[str, Any], key: str) -> Any:
    summary = meta.get("summary")
    return summary.get(key) if isinstance(summary, Mapping) else None


def run_row(record: RunRecord, live: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """The compact row used by Dashboard, History and Compare."""
    meta = record.meta or {}
    summary = meta.get("summary") if isinstance(meta.get("summary"), Mapping) else {}
    request = meta.get("request") if isinstance(meta.get("request"), Mapping) else {}
    dataset = meta.get("dataset") if isinstance(meta.get("dataset"), Mapping) else {}
    settings = (
        meta.get("effective_settings")
        if isinstance(meta.get("effective_settings"), Mapping)
        else {}
    )
    orders = settings.get("orders") if isinstance(settings.get("orders"), Mapping) else {}
    strategy = (
        settings.get("strategy") if isinstance(settings.get("strategy"), Mapping) else {}
    )
    return {
        "run_id": record.run_id,
        "created_at": record.created_at,
        "updated_at": record.updated_at,
        "status": record.status,
        "complete": bool(summary.get("complete", False)),
        "experimental": bool(meta.get("experimental", True)),
        "dataset": dataset.get("name") or request.get("dataset"),
        "dataset_bars": dataset.get("bars"),
        "date_range": meta.get("date_range"),
        "stop_loss": request.get("stop_loss"),
        "take_profit": request.get("take_profit"),
        "stop_loss_pips": request.get("stop_loss_pips", orders.get("stop_loss_pips")),
        "take_profit_pips": request.get("take_profit_pips", orders.get("take_profit_pips")),
        "confluence": {
            "tolerance_pips": strategy.get(
                "confluence_tolerance_pips",
                request.get("confluence_tolerance_pips"),
            ),
            "entry_reference": strategy.get(
                "confluence_entry_reference",
                request.get("confluence_entry_reference"),
            ),
            "credit_ownership": strategy.get(
                "line_credit_ownership",
                request.get("line_credit_ownership"),
            ),
        },
        "label": request.get("label") or "",
        "trades": summary.get("trades"),
        "buy_trades": summary.get("buy_trades"),
        "sell_trades": summary.get("sell_trades"),
        "trades_complete": summary.get("trades_complete"),
        "net_profit": summary.get("net_profit"),
        "gross_profit": summary.get("gross_profit"),
        "win_rate": summary.get("win_rate"),
        "profit_factor": summary.get("profit_factor"),
        "max_drawdown": summary.get("max_drawdown"),
        "performance_valid": summary.get("performance_valid"),
        "warnings": summary.get("warnings") or [],
        "error": meta.get("error") or record.error,
        "has_report": record.has_report,
        "live": dict(live) if live else None,
    }


def build_overview(rows: Iterable[Mapping[str, Any]], recent: int = 8) -> dict[str, Any]:
    """Dashboard statistics, all derived from stored metadata only."""
    rows = list(rows)
    counts = {"total": len(rows)}
    for status in ("CREATED", "QUEUED", "RUNNING", "COMPLETED", "FAILED", "ABORTED", "ABANDONED"):
        counts[status.lower()] = sum(1 for row in rows if row["status"] == status)
    buy = sum(int(row["buy_trades"] or 0) for row in rows)
    sell = sum(int(row["sell_trades"] or 0) for row in rows)
    completed = [row for row in rows if row["status"] == "COMPLETED"]
    net = [row["net_profit"] for row in completed if isinstance(row["net_profit"], (int, float))]
    latest = rows[0] if rows else None
    return {
        "totals": {
            **counts,
            "buy_trades": buy,
            "sell_trades": sell,
            "net_profit": round(sum(net), 2) if net else None,
        },
        "latest": latest,
        "recent": rows[:recent],
        "trade_count_definition": (
            "Closed trades only. Open positions are excluded, except positions closed "
            "by the engine's existing END_OF_DATA flatten rule."
        ),
    }


def compare_rows(rows: list[Mapping[str, Any]]) -> dict[str, Any]:
    """Side-by-side rows plus the setting differences, without ranking anything."""
    keys = (
        ("dataset", "Dataset"),
        ("date_range", "Date range"),
        ("stop_loss", "Stop loss ($)"),
        ("take_profit", "Take profit ($)"),
        ("confluence.tolerance_pips", "Confluence tolerance (pips)"),
        ("confluence.entry_reference", "Entry reference"),
        ("confluence.credit_ownership", "Credit ownership"),
    )
    differences: list[dict[str, Any]] = []

    def resolve(row: Mapping[str, Any], dotted: str) -> Any:
        value: Any = row
        for part in dotted.split("."):
            if not isinstance(value, Mapping):
                return None
            value = value.get(part)
        return value

    for dotted, label in keys:
        values = [resolve(row, dotted) for row in rows]
        if len({json.dumps(value, sort_keys=True) for value in values}) > 1:
            differences.append(
                {
                    "key": dotted,
                    "label": label,
                    "values": values,
                }
            )
    return {
        "runs": list(rows),
        "differences": differences,
        "identical_settings": not differences,
        "note": (
            "Runs are shown side by side; nothing is ranked and no winner is declared. "
            "Highlighted rows differ in configuration and are not directly comparable."
        ),
    }


def compare_csv(rows: list[Mapping[str, Any]]) -> str:
    columns = [
        "run_id",
        "created_at",
        "status",
        "dataset",
        "start",
        "end",
        "stop_loss",
        "take_profit",
        "confluence_tolerance_pips",
        "confluence_entry_reference",
        "line_credit_ownership",
        "trades",
        "buy_trades",
        "sell_trades",
        "net_profit",
        "gross_profit",
        "win_rate",
        "profit_factor",
        "max_drawdown_amount",
        "complete",
        "error",
    ]
    buffer = io.StringIO()
    writer = csv.DictWriter(buffer, fieldnames=columns, lineterminator="\n")
    writer.writeheader()
    for row in rows:
        confluence = row.get("confluence") or {}
        date_range = row.get("date_range") or {}
        drawdown = row.get("max_drawdown") or {}
        writer.writerow(
            {
                "run_id": row["run_id"],
                "created_at": row.get("created_at"),
                "status": row.get("status"),
                "dataset": row.get("dataset"),
                "start": date_range.get("start"),
                "end": date_range.get("end"),
                "stop_loss": row.get("stop_loss"),
                "take_profit": row.get("take_profit"),
                "confluence_tolerance_pips": confluence.get("tolerance_pips"),
                "confluence_entry_reference": confluence.get("entry_reference"),
                "line_credit_ownership": confluence.get("credit_ownership"),
                "trades": row.get("trades"),
                "buy_trades": row.get("buy_trades"),
                "sell_trades": row.get("sell_trades"),
                "net_profit": row.get("net_profit"),
                "gross_profit": row.get("gross_profit"),
                "win_rate": row.get("win_rate"),
                "profit_factor": row.get("profit_factor"),
                "max_drawdown_amount": drawdown.get("amount")
                if isinstance(drawdown, Mapping)
                else None,
                "complete": row.get("complete"),
                "error": row.get("error") or "",
            }
        )
    return buffer.getvalue()


# ---------------------------------------------------------------------------
# Server
# ---------------------------------------------------------------------------


class WebUIServer(ThreadingHTTPServer):
    """Threaded localhost server carrying the runner and the static directory."""

    daemon_threads = True
    allow_reuse_address = True

    def __init__(
        self,
        address: tuple[str, int],
        *,
        runner: BacktestRunner,
        static_dir: Path | str = STATIC_DIR,
        verbose: bool = False,
    ) -> None:
        if address[0] not in LOOPBACK_HOSTS:
            raise ValueError(
                f"refusing to bind to {address[0]!r}: this application is loopback-only"
            )
        self.runner = runner
        self.store = runner.store
        self.static_dir = Path(static_dir)
        self.verbose = verbose
        super().__init__(address, WebUIRequestHandler)

    @property
    def origin(self) -> str:
        host, port = self.server_address[0], self.server_address[1]
        return f"http://{host}:{port}"

    def log_request_line(self, message: str) -> None:
        if self.verbose:
            print(message, file=sys.stderr, flush=True)


class WebUIRequestHandler(BaseHTTPRequestHandler):
    server_version = "XAUUSDWebUI/1.0"
    protocol_version = "HTTP/1.1"

    # -- plumbing ---------------------------------------------------------

    def log_message(self, format: str, *args: object) -> None:  # noqa: A002
        # Access logs are intentionally quiet: the UI polls twice a second and
        # the noise would bury real errors.  Errors are logged explicitly.
        return

    @property
    def runner(self) -> BacktestRunner:
        return self.server.runner  # type: ignore[attr-defined]

    @property
    def store(self) -> RunStore:
        return self.server.store  # type: ignore[attr-defined]

    def _host_allowed(self) -> bool:
        host = (self.headers.get("Host") or "").strip().lower()
        if not host:
            return False
        name = host.rsplit(":", 1)[0].strip("[]")
        return name in LOOPBACK_HOSTS

    def _origin_allowed(self) -> bool:
        origin = self.headers.get("Origin")
        if not origin:
            return True
        allowed = {
            f"http://127.0.0.1:{self.server.server_address[1]}",
            f"http://localhost:{self.server.server_address[1]}",
            f"http://[::1]:{self.server.server_address[1]}",
        }
        return origin.rstrip("/") in allowed

    def _send(
        self,
        status: int,
        body: bytes,
        content_type: str,
        *,
        extra_headers: Mapping[str, str] | None = None,
    ) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Frame-Options", "DENY")
        if status >= 400:
            # An error may be answered before the request body was consumed;
            # closing the connection keeps the response unambiguous.
            self.close_connection = True
            self.send_header("Connection", "close")
        for key, value in (extra_headers or {}).items():
            self.send_header(key, value)
        self.end_headers()
        if self.command != "HEAD" and body:
            self.wfile.write(body)

    def _send_json(self, payload: Any, status: int = 200) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self._send(status, body, "application/json; charset=utf-8")

    def send_error_json(
        self, status: int, code: str, message: str, **extra: Any
    ) -> None:
        payload = {"error": {"code": code, "message": message, **extra}}
        self._send_json(payload, status)

    def _capture_body(self) -> None:
        """Read the request body once, with a hard size limit."""
        length_header = self.headers.get("Content-Length")
        try:
            length = int(length_header or 0)
        except (TypeError, ValueError):
            self._body = b""
            raise _BodyError(HTTPStatus.BAD_REQUEST, "invalid_content_length", "invalid request body")
        if length <= 0:
            self._body = b""
            return
        if length > MAX_BODY_BYTES:
            # Drain a bounded amount so the client can read the 413 cleanly.
            try:
                self.rfile.read(min(length, MAX_BODY_BYTES * 2))
            except OSError:  # pragma: no cover - client vanished
                pass
            self._body = b""
            raise _BodyError(
                HTTPStatus.REQUEST_ENTITY_TOO_LARGE,
                "body_too_large",
                f"request bodies are limited to {MAX_BODY_BYTES} bytes",
            )
        self._body = self.rfile.read(length)

    def _read_json_body(self) -> dict[str, Any]:
        raw = getattr(self, "_body", b"") or b""
        if not raw:
            raise _BodyError(HTTPStatus.BAD_REQUEST, "empty_body", "a JSON body is required")
        try:
            payload = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            raise _BodyError(HTTPStatus.BAD_REQUEST, "invalid_json", "the body is not valid UTF-8 JSON")
        if not isinstance(payload, dict):
            raise _BodyError(
                HTTPStatus.BAD_REQUEST, "invalid_json", "the JSON body must be an object"
            )
        return payload

    # -- HTTP verbs -------------------------------------------------------

    def do_HEAD(self) -> None:  # noqa: N802 - stdlib naming
        self.do_GET()

    def do_GET(self) -> None:  # noqa: N802
        self._dispatch("GET")

    def do_POST(self) -> None:  # noqa: N802
        try:
            self._capture_body()
        except _BodyError as exc:
            self.send_error_json(int(exc.status), exc.code, exc.message)
            return
        self._dispatch("POST")

    def do_PUT(self) -> None:  # noqa: N802
        self.send_error_json(HTTPStatus.METHOD_NOT_ALLOWED, "method_not_allowed", "only GET and POST are supported")

    def do_PATCH(self) -> None:  # noqa: N802
        self.do_PUT()

    def do_DELETE(self) -> None:  # noqa: N802
        self.do_PUT()

    def do_OPTIONS(self) -> None:  # noqa: N802
        self.send_error_json(HTTPStatus.METHOD_NOT_ALLOWED, "method_not_allowed", "only GET and POST are supported")

    # -- dispatch ---------------------------------------------------------

    def _dispatch(self, method: str) -> None:
        if not self._host_allowed():
            self.send_error_json(
                HTTPStatus.BAD_REQUEST,
                "invalid_host",
                "this server only answers requests addressed to the loopback interface",
            )
            return
        try:
            parts = [unquote(part) for part in urlsplit(self.path).path.split("/") if part]
            query = parse_qs(urlsplit(self.path).query)
            if not parts:
                self._static("index.html")
                return
            if parts[0] in STATIC_FILES and len(parts) == 1:
                self._static(parts[0])
                return
            if parts[0] != "api":
                self.send_error_json(HTTPStatus.NOT_FOUND, "not_found", "unknown route")
                return
            self._api(method, parts[1:], query)
        except _BodyError as exc:
            self.send_error_json(int(exc.status), exc.code, exc.message)
        except BrokenPipeError:  # pragma: no cover - client went away
            return
        except Exception:  # pragma: no cover - last-resort guard
            traceback.print_exc()
            self.send_error_json(
                HTTPStatus.INTERNAL_SERVER_ERROR,
                "internal_error",
                "the server could not complete this request",
            )

    def _api(self, method: str, parts: list[str], query: Mapping[str, list[str]]) -> None:
        if parts == ["health"]:
            self._require(method, "GET")
            self._send_json(
                {
                    "ok": True,
                    "service": "xauusd-backtest-ui",
                    "loopback_only": True,
                    "active_run": self.runner.active_snapshot(),
                }
            )
            return

        if parts == ["bootstrap"]:
            self._require(method, "GET")
            self._guard(self._bootstrap)
            return

        if parts == ["broker-profile"]:
            if method == "GET":
                self._guard(lambda: self._send_json(self.runner.get_broker_profile()))
            elif method == "POST":
                if not self._origin_allowed():
                    raise _BodyError(HTTPStatus.FORBIDDEN, "invalid_origin", "cross-origin requests are refused")
                payload = self._read_json_body()
                self._guard(lambda: self._send_json({"broker_profile": self.runner.save_broker_profile(payload)}))
            else:
                self._require(method, "GET")
            return

        if parts[:2] == ["broker-profile", "calendar.csv"]:
            self._require(method, "GET")
            body = self.runner.calendar_csv_export().encode("utf-8")
            self._send(
                HTTPStatus.OK,
                body,
                "text/csv; charset=utf-8",
                extra_headers={
                    "Content-Disposition": 'attachment; filename="session-calendar.csv"'
                },
            )
            return

        if parts[:2] == ["broker-profile", "calendar"]:
            if method == "GET":
                start = (query.get("start") or [None])[0]
                end = (query.get("end") or [None])[0]
                self._guard(lambda: self._send_json(self.runner.calendar_preview(start, end)))
            elif method == "POST":
                if not self._origin_allowed():
                    raise _BodyError(HTTPStatus.FORBIDDEN, "invalid_origin", "cross-origin requests are refused")
                payload = self._read_json_body()
                text = payload.get("csv") if isinstance(payload, Mapping) else None
                if not isinstance(text, str):
                    raise _BodyError(HTTPStatus.BAD_REQUEST, "invalid_request", "send {\"csv\": \"...\"}")
                self._guard(lambda: self._send_json(self.runner.calendar_csv_import(text)))
            else:
                self._require(method, "GET")
            return

        if parts == ["overview"]:
            self._require(method, "GET")
            self._guard(self._overview)
            return

        if parts == ["runs"]:
            if method == "GET":
                self._guard(self._list_runs, query)
            else:
                self._guard(self._create_run)
            return

        if parts == ["preview"]:
            self._require(method, "POST")
            self._guard(self._preview)
            return

        if parts == ["compare"]:
            self._require(method, "GET")
            self._guard(self._compare, query)
            return

        if len(parts) >= 2 and parts[0] == "runs":
            run_id = parts[1]
            tail = parts[2:]
            if method != "GET":
                self.send_error_json(
                    HTTPStatus.METHOD_NOT_ALLOWED, "method_not_allowed", "use POST /api/runs to start a run"
                )
                return
            if not tail:
                self._guard(self._get_run, run_id)
                return
            if tail == ["report"]:
                self._guard(self._report, run_id)
                return
            if len(tail) == 2 and tail[0] == "export":
                self._guard(self._export, run_id, tail[1])
                return
        self.send_error_json(HTTPStatus.NOT_FOUND, "not_found", "unknown route")

    def _require(self, method: str, expected: str) -> None:
        if method != expected:
            raise _BodyError(
                HTTPStatus.METHOD_NOT_ALLOWED,
                "method_not_allowed",
                f"use {expected} for this endpoint",
            )

    def _guard(self, handler: Callable[..., None], *args: Any) -> None:
        try:
            handler(*args)
        except RunnerValidationError as exc:
            self.send_error_json(
                HTTPStatus.BAD_REQUEST, "invalid_request", exc.message, fields=exc.errors
            )
        except RunnerBusyError as exc:
            self.send_error_json(
                HTTPStatus.CONFLICT,
                "run_in_progress",
                "a backtest is already running; wait for it to finish",
                active_run_id=exc.active_run_id,
            )
        except RunnerConfigError as exc:
            traceback.print_exc()
            self.send_error_json(
                HTTPStatus.INTERNAL_SERVER_ERROR,
                "configuration_error",
                str(exc),
            )
        except InvalidRunIdError:
            self.send_error_json(HTTPStatus.BAD_REQUEST, "invalid_run_id", "unknown run id")
        except InvalidFilenameError:
            self.send_error_json(HTTPStatus.BAD_REQUEST, "invalid_artifact", "unknown artifact")
        except (RunNotFoundError, ArtifactNotFoundError):
            self.send_error_json(HTTPStatus.NOT_FOUND, "not_found", "no such run or artifact")
        except CorruptedRunError:
            self.send_error_json(
                HTTPStatus.INTERNAL_SERVER_ERROR,
                "corrupted_run",
                "the stored run data is not readable JSON",
            )
        except StoreError:
            traceback.print_exc()
            self.send_error_json(
                HTTPStatus.INTERNAL_SERVER_ERROR,
                "storage_error",
                "the run storage layer reported an error",
            )

    # -- endpoints --------------------------------------------------------

    def _bootstrap(self) -> None:
        self._send_json(self.runner.bootstrap())

    def _rows(self) -> list[dict[str, Any]]:
        active = self.runner.active_snapshot()
        active_id = str(active["run_id"]) if active else None
        rows = []
        for record in self.store.list_runs():
            live = active if active and active_id == record.run_id else None
            rows.append(run_row(record, live))
        return rows

    def _overview(self) -> None:
        self._send_json(build_overview(self._rows()))

    def _list_runs(self, query: Mapping[str, list[str]]) -> None:
        rows = self._rows()

        def first(name: str) -> str | None:
            values = query.get(name)
            return values[0] if values else None

        status = first("status")
        if status:
            rows = [row for row in rows if row["status"] == status.upper()]
        dataset = first("dataset")
        if dataset:
            rows = [row for row in rows if row["dataset"] == dataset]
        experimental = first("experimental")
        if experimental in {"true", "false"}:
            wanted = experimental == "true"
            rows = [row for row in rows if bool(row["experimental"]) is wanted]
        date_from = first("from")
        if date_from:
            rows = [row for row in rows if (row["created_at"] or "")[:10] >= date_from]
        date_to = first("to")
        if date_to:
            rows = [row for row in rows if (row["created_at"] or "")[:10] <= date_to]
        self._send_json(
            {
                "runs": rows,
                "count": len(rows),
                "trade_count_definition": (
                    "Closed trades only. Open positions are excluded, except positions "
                    "closed by the engine's existing END_OF_DATA flatten rule."
                ),
            }
        )

    def _get_run(self, run_id: str) -> None:
        self._send_json(self.runner.describe(run_id))

    def _report(self, run_id: str) -> None:
        body = self.store.read_run_artifact(run_id, REPORT_FILENAME)
        self._send(HTTPStatus.OK, body, "application/json; charset=utf-8")

    def _export(self, run_id: str, filename: str) -> None:
        entry = EXPORT_FILES.get(filename)
        if entry is None:
            raise InvalidFilenameError(f"unsupported export {filename!r}")
        content_type, stored_name = entry
        if stored_name == TRADE_ANALYSIS_FILENAME:
            # The advanced analysis is an optional artifact: serve it only when the
            # run actually registered it, so a file left behind by an interrupted
            # or failed write is never presented as a published result.
            registered = (self.store.get_run(run_id).meta or {}).get("artifacts")
            published = (
                {str(value) for value in registered.values()}
                if isinstance(registered, Mapping) else set()
            )
            if stored_name not in published:
                raise ArtifactNotFoundError(
                    f"run {run_id} has no registered {stored_name}"
                )
        body = self.store.read_run_artifact(run_id, stored_name)
        disposition = f'attachment; filename="{run_id}-{stored_name}"'
        self._send(
            HTTPStatus.OK,
            body,
            content_type,
            extra_headers={"Content-Disposition": disposition},
        )

    def _preview(self) -> None:
        payload = self._read_json_body()
        prepared = self.runner.validate(payload)
        self._send_json({"valid": True, "review": prepared.review()})

    def _create_run(self) -> None:
        if not self._origin_allowed():
            raise _BodyError(HTTPStatus.FORBIDDEN, "invalid_origin", "cross-origin requests are refused")
        payload = self._read_json_body()
        run = self.runner.submit(payload)
        self._send_json({"run": run}, HTTPStatus.ACCEPTED)

    def _compare(self, query: Mapping[str, list[str]]) -> None:
        raw = (query.get("ids") or [""])[0]
        ids = [value.strip() for value in raw.split(",") if value.strip()]
        if not ids:
            raise RunnerValidationError({"ids": "select at least one run to compare"})
        if len(ids) > 8:
            raise RunnerValidationError({"ids": "at most 8 runs can be compared at once"})
        by_id = {row["run_id"]: row for row in self._rows()}
        missing = [run_id for run_id in ids if run_id not in by_id]
        if missing:
            raise RunnerValidationError({"ids": f"unknown runs: {', '.join(missing)}"})
        rows = [by_id[run_id] for run_id in ids]
        if (query.get("format") or [""])[0] == "csv":
            body = compare_csv(rows).encode("utf-8")
            self._send(
                HTTPStatus.OK,
                body,
                "text/csv; charset=utf-8",
                extra_headers={
                    "Content-Disposition": 'attachment; filename="comparison.csv"'
                },
            )
            return
        self._send_json(compare_rows(rows))

    # -- static -----------------------------------------------------------

    def _static(self, name: str) -> None:
        content_type = STATIC_FILES.get(name)
        if content_type is None:
            self.send_error_json(HTTPStatus.NOT_FOUND, "not_found", "unknown asset")
            return
        path = self.server.static_dir / name  # type: ignore[attr-defined]
        try:
            body = path.read_bytes()
        except OSError:
            self.send_error_json(
                HTTPStatus.NOT_FOUND, "not_found", "the front-end asset is not installed"
            )
            return
        self._send(HTTPStatus.OK, body, content_type)


class _BodyError(Exception):
    def __init__(self, status: HTTPStatus, code: str, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message


# ---------------------------------------------------------------------------
# Launcher
# ---------------------------------------------------------------------------


def find_project_root(start: Path) -> Path:
    """Locate the project root (the directory containing ``config/default.yaml``)."""
    for candidate in [start, *start.parents]:
        if (candidate / "config" / "default.yaml").is_file():
            return candidate
    raise SystemExit(
        "could not find config/default.yaml; run this from the project directory "
        "or pass --project-root"
    )


def build_server(
    *,
    host: str = "127.0.0.1",
    port: int = DEFAULT_PORT,
    project_root: Path,
    runs_root: Path | None = None,
    config_path: Path | None = None,
    verbose: bool = False,
) -> WebUIServer:
    store = RunStore(runs_root or (project_root / "web_runs"))
    runner = BacktestRunner(
        store,
        project_root,
        config_path=config_path or (project_root / "config" / "default.yaml"),
    )
    recovered = runner.recover_interrupted()
    if recovered:
        print(
            f"marked {len(recovered)} interrupted run(s) as ABANDONED: {', '.join(recovered)}",
            file=sys.stderr,
        )
    return WebUIServer((host, port), runner=runner, verbose=verbose)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m xauusd_bot.webui",
        description="Local manual-backtest control panel (loopback only).",
    )
    parser.add_argument("--host", default="127.0.0.1", help="loopback address (default 127.0.0.1)")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT, help=f"port (default {DEFAULT_PORT})")
    parser.add_argument("--project-root", default=None, help="project directory")
    parser.add_argument("--runs-root", default=None, help="where run data is stored")
    parser.add_argument("--config", default=None, help="alternative YAML configuration")
    parser.add_argument("--verbose", action="store_true", help="log every request to stderr")
    args = parser.parse_args(argv)

    if args.host not in LOOPBACK_HOSTS:
        print(
            f"error: refusing to bind to {args.host!r}. This application is loopback-only "
            "(127.0.0.1); exposing it to a network is not supported.",
            file=sys.stderr,
        )
        return 2

    project_root = (
        Path(args.project_root).resolve()
        if args.project_root
        else find_project_root(Path.cwd().resolve())
    )
    runs_root = Path(args.runs_root).resolve() if args.runs_root else None
    config_path = Path(args.config).resolve() if args.config else None

    try:
        server = build_server(
            host=args.host,
            port=args.port,
            project_root=project_root,
            runs_root=runs_root,
            config_path=config_path,
            verbose=args.verbose,
        )
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    url = f"http://{args.host}:{server.server_address[1]}"
    print("XAUUSD backtest control panel")
    print(f"  project root : {project_root}")
    print(f"  run storage  : {server.store.root}")
    print(f"  listening on : {url}  (loopback only)")
    print("  press Ctrl+C to stop")
    try:
        server.serve_forever(poll_interval=0.2)
    except KeyboardInterrupt:
        print("\nstopping…", file=sys.stderr)
    finally:
        server.shutdown()
        server.server_close()
    return 0


if __name__ == "__main__":  # pragma: no cover - module entry
    raise SystemExit(main())
