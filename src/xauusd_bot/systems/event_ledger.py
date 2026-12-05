"""Append-only, per-run JSONL ledger for decisions and trade lifecycle events.

The ledger is an audit artifact. It is not a strategy input, is not used to
reconstruct BotState during a replay, and never writes to the OOS exposure log.
Each run owns a new file opened with O_EXCL; existing run history is never
replaced or truncated.
"""

from __future__ import annotations

import json
import os
import threading
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Any, Mapping, Sequence

EVENT_SCHEMA_VERSION = 1


class EventLedgerError(OSError):
    """The per-run event ledger could not be created or written safely."""


def _timestamp_utc(value: datetime | str | None) -> str:
    if value is None:
        moment = datetime.now(timezone.utc)
    elif isinstance(value, datetime):
        moment = value
    elif isinstance(value, str):
        text = value.strip()
        if not text:
            raise ValueError("event timestamp must not be empty")
        moment = datetime.fromisoformat(text.replace("Z", "+00:00"))
    else:
        raise TypeError("event timestamp must be datetime, ISO text, or None")

    if moment.tzinfo is None:
        # Engine timestamps are naive UTC by project convention.
        moment = moment.replace(tzinfo=timezone.utc)
    else:
        moment = moment.astimezone(timezone.utc)
    return moment.isoformat(timespec="auto").replace("+00:00", "Z")


def _json_default(value: Any) -> Any:
    if isinstance(value, datetime):
        return _timestamp_utc(value)
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, Path):
        return value.as_posix()
    to_dict = getattr(value, "to_dict", None)
    if callable(to_dict):
        return to_dict()
    raise TypeError(f"unsupported event payload value: {type(value).__name__}")


def _validate_payload(payload: Mapping[str, Any] | None) -> dict[str, Any]:
    if payload is None:
        return {}
    if not isinstance(payload, Mapping):
        raise TypeError("event payload must be a mapping")
    # Round-trip before writing so NaN/Infinity and unsupported objects cannot
    # leave a partial or non-standard JSON line in the append-only ledger.
    return json.loads(
        json.dumps(
            dict(payload),
            ensure_ascii=False,
            allow_nan=False,
            sort_keys=True,
            separators=(",", ":"),
            default=_json_default,
        )
    )


class EventLedgerWriter:
    """Exclusive-create JSONL writer with stable sequence and entity links.

    ``emit`` flushes each record to the OS file cache, and fsyncs periodically
    plus on ``finish``. This keeps the file useful after an interrupted run
    without imposing one fsync per event on longer historical replays.
    """

    def __init__(
        self,
        path: str | Path,
        *,
        run_id: str,
        instrument: str,
        fsync_every: int = 128,
    ) -> None:
        if not isinstance(run_id, str) or not run_id:
            raise ValueError("run_id must be a non-empty string")
        if not isinstance(instrument, str) or not instrument:
            raise ValueError("instrument must be a non-empty string")
        if fsync_every < 1:
            raise ValueError("fsync_every must be at least one")
        self.path = Path(path)
        self.run_id = run_id
        self.instrument = instrument
        self.fsync_every = int(fsync_every)
        self._sequence = 0
        self._closed = False
        self._lock = threading.RLock()
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            fd = os.open(
                self.path,
                os.O_WRONLY | os.O_CREAT | os.O_EXCL,
                0o644,
            )
            self._handle = os.fdopen(fd, "w", encoding="utf-8", newline="\n")
        except FileExistsError as exc:
            raise EventLedgerError(
                f"event ledger already exists; refusing to overwrite: {self.path}"
            ) from exc
        except OSError as exc:
            raise EventLedgerError(
                f"could not create event ledger {self.path}: {exc}"
            ) from exc

    @classmethod
    def resume(
        cls,
        path: str | Path,
        *,
        run_id: str,
        instrument: str,
        fsync_every: int = 128,
    ) -> "EventLedgerWriter":
        """Resume an interrupted run by validating and appending to its ledger.

        This is intended only for startup recovery after the previous process
        is gone. It never truncates or rewrites an existing byte.
        """
        if fsync_every < 1:
            raise ValueError("fsync_every must be at least one")
        if not isinstance(run_id, str) or not run_id:
            raise ValueError("run_id must be a non-empty string")
        if not isinstance(instrument, str) or not instrument:
            raise ValueError("instrument must be a non-empty string")
        target = Path(path)
        if not target.is_file():
            raise EventLedgerError(f"cannot resume missing event ledger: {target}")
        sequence = 0
        try:
            with target.open("r", encoding="utf-8") as reader:
                for line_number, line in enumerate(reader, start=1):
                    if not line.endswith("\n"):
                        raise EventLedgerError(
                            f"event ledger has an incomplete final line at {line_number}: {target}"
                        )
                    record = json.loads(line)
                    expected = sequence + 1
                    if (
                        record.get("schema_version") != EVENT_SCHEMA_VERSION
                        or record.get("run_id") != run_id
                        or record.get("instrument") != instrument
                        or record.get("sequence") != expected
                        or record.get("event_id") != f"{run_id}:{expected:09d}"
                    ):
                        raise EventLedgerError(
                            f"event ledger sequence/schema mismatch at line {line_number}: {target}"
                        )
                    if str(record.get("event_type", "")).upper().startswith("RUN_") and record.get("event_type") in {
                        "RUN_COMPLETED", "RUN_ABORTED", "RUN_FAILED", "RUN_ABANDONED"
                    }:
                        raise EventLedgerError(
                            f"cannot resume a ledger that already has a terminal event: {target}"
                        )
                    sequence = expected
            fd = os.open(target, os.O_WRONLY | os.O_APPEND)
            writer = cls.__new__(cls)
            writer.path = target
            writer.run_id = run_id
            writer.instrument = instrument
            writer.fsync_every = int(fsync_every)
            writer._sequence = sequence
            writer._closed = False
            writer._lock = threading.RLock()
            writer._handle = os.fdopen(fd, "a", encoding="utf-8", newline="\n")
            return writer
        except EventLedgerError:
            raise
        except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
            raise EventLedgerError(f"could not validate/resume event ledger {target}: {exc}") from exc

    @property
    def event_count(self) -> int:
        return self._sequence

    @property
    def closed(self) -> bool:
        return self._closed

    def emit(
        self,
        event_type: str,
        *,
        occurred_at: datetime | str | None = None,
        source_system: str,
        payload: Mapping[str, Any] | None = None,
        candle_id: str | None = None,
        line_snapshot_ids: Mapping[str, str | None] | None = None,
        line_ids: Sequence[str] | None = None,
        candidate_id: str | None = None,
        decision_id: str | None = None,
        order_id: str | None = None,
        fill_id: str | None = None,
        trade_id: str | None = None,
    ) -> dict[str, Any]:
        if not isinstance(event_type, str) or not event_type.strip():
            raise ValueError("event_type must be non-empty text")
        if not isinstance(source_system, str) or not source_system.strip():
            raise ValueError("source_system must be non-empty text")

        recorded_at = datetime.now(timezone.utc)
        event_time = occurred_at if occurred_at is not None else recorded_at
        record: dict[str, Any] = {
            "schema_version": EVENT_SCHEMA_VERSION,
            "run_id": self.run_id,
            "sequence": 0,
            "event_id": "",
            "event_type": event_type.strip().upper(),
            "event_time_utc": _timestamp_utc(event_time),
            "recorded_at_utc": _timestamp_utc(recorded_at),
            "event_time_basis": (
                "explicit_event_time" if occurred_at is not None else "recorded_wall_clock"
            ),
            "source_system": source_system.strip(),
            "instrument": self.instrument,
            "payload": _validate_payload(payload),
        }
        optional_ids = {
            "candle_id": candle_id,
            "candidate_id": candidate_id,
            "decision_id": decision_id,
            "order_id": order_id,
            "fill_id": fill_id,
            "trade_id": trade_id,
        }
        for name, value in optional_ids.items():
            if value is not None:
                record[name] = str(value)
        if line_snapshot_ids is not None:
            record["line_snapshot_ids"] = {
                str(key): (str(value) if value is not None else None)
                for key, value in line_snapshot_ids.items()
            }
        if line_ids is not None:
            if isinstance(line_ids, (str, bytes)):
                raise TypeError("line_ids must be a sequence of line identifiers, not text")
            normalized_line_ids = [str(value) for value in line_ids]
            if any(not value for value in normalized_line_ids):
                raise ValueError("line_ids must not contain empty identifiers")
            record["line_ids"] = list(dict.fromkeys(normalized_line_ids))

        with self._lock:
            if self._closed:
                raise EventLedgerError("event ledger is already closed")
            sequence = self._sequence + 1
            record["sequence"] = sequence
            record["event_id"] = f"{self.run_id}:{sequence:09d}"
            try:
                line = json.dumps(
                    record,
                    ensure_ascii=False,
                    allow_nan=False,
                    sort_keys=True,
                    separators=(",", ":"),
                    default=_json_default,
                )
                self._handle.write(line + "\n")
                self._handle.flush()
                if sequence % self.fsync_every == 0:
                    os.fsync(self._handle.fileno())
            except (OSError, TypeError, ValueError) as exc:
                raise EventLedgerError(
                    f"could not append event {event_type!r} to {self.path}: {exc}"
                ) from exc
            self._sequence = sequence
        return record

    def finish(
        self,
        status: str,
        *,
        occurred_at: datetime | str | None = None,
        payload: Mapping[str, Any] | None = None,
        source_system: str = "runner",
    ) -> None:
        """Append exactly one terminal event and durably close the file.

        The re-entrant lock makes the terminal marker atomic relative to other
        emitters: concurrent shutdown/recovery paths cannot append two final
        events or write after the terminal marker.
        """
        terminal = str(status).strip().upper()
        if terminal not in {"COMPLETED", "ABORTED", "FAILED", "ABANDONED"}:
            raise ValueError(f"unsupported terminal run status: {status!r}")
        with self._lock:
            if self._closed:
                return
            self.emit(
                f"RUN_{terminal}",
                occurred_at=occurred_at,
                source_system=source_system,
                payload=payload,
            )
            try:
                self._handle.flush()
                os.fsync(self._handle.fileno())
                self._handle.close()
            except OSError as exc:
                raise EventLedgerError(
                    f"could not finalize event ledger {self.path}: {exc}"
                ) from exc
            finally:
                self._closed = True

    def close(self) -> None:
        """Close without writing a terminal marker (for creation failures only)."""
        with self._lock:
            if self._closed:
                return
            try:
                self._handle.flush()
                os.fsync(self._handle.fileno())
                self._handle.close()
            except OSError as exc:
                raise EventLedgerError(
                    f"could not close event ledger {self.path}: {exc}"
                ) from exc
            finally:
                self._closed = True

    def __enter__(self) -> "EventLedgerWriter":
        return self

    def __exit__(self, exc_type, exc, traceback) -> None:
        if not self._closed:
            self.close()
