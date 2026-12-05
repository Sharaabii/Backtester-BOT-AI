"""Isolated storage layer for manually launched Web UI backtests.

This module is deliberately independent of the trading engine and of
``xauusd_bot.audit``.  It owns nothing but *where* a run's files live and *how*
they are written; it never imports the backtest engine, never computes a
strategy value and never calculates a metric.

Layout
------
::

    <root>/                       # default "web_runs", always configurable
        <run_id>/                 # one directory per run, never reused
            meta.json             # written here (schema below)
            report.json           # written here by a future runner
            trades.csv            # later phase
            equity.csv            # later phase
            events.jsonl          # append-only decision/execution ledger
            stdout.log            # later phase
            .meta.lock            # internal advisory lock for metadata updates

``report.json``, ``trades.csv`` and ``equity.csv`` are published by the runner
through this module: JSON goes through :meth:`RunStore.write_run_json`, CSV text
through :meth:`RunStore.write_run_csv`. The ``events.jsonl`` ledger is created
with :class:`xauusd_bot.systems.event_ledger.EventLedgerWriter`, using exclusive
creation and append-only JSONL records. It is readable through this store's
artifact allowlist and is never rewritten or regenerated from the summary report.

``run_id`` is ``YYYYMMDDTHHMMSSZ-<8 hex>``: a UTC timestamp plus 32 bits of
``secrets`` entropy, only characters that are safe on every filesystem, and a
name that can never contain a path separator or a relative component.

Writer contract
---------------
* ``meta.json`` is created **once**, by :meth:`RunStore.create_run`, with
  ``status: CREATED``.  Later changes go through :meth:`RunStore.update_run_meta`,
  which is a lock-protected read-modify-write that keeps every key it is not
  asked to change.
* ``report.json`` is **write-once**. A second attempt raises
  :class:`RunConflictError` instead of replacing the first result.
* ``events.jsonl`` is created exclusively for one run and only receives new
  complete JSON records with monotonic sequence numbers. Existing lines are
  never edited, truncated or replaced; interrupted runs retain their prefix.
* Every JSON write is serialised *before* a temporary file is created, the
  temporary file is created with ``O_EXCL`` in the destination directory, is
  flushed and ``fsync``-ed, and is then published with a primitive that cannot
  replace an existing name:

  - POSIX: ``os.link(temp, destination)`` — atomic, fails with ``EEXIST`` if the
    name is taken.  On a filesystem without hard links there is no portable
    no-overwrite publication, so the write is refused with
    :class:`StoreWriteError` rather than weakened (this path is untested here:
    the development host is Windows).
  - Windows: ``os.link`` first (NTFS supports it and also fails with
    ``EEXIST``), otherwise ``MoveFileExW(temp, destination, 0)`` — a same-volume
    move **without** ``MOVEFILE_REPLACE_EXISTING``, which fails with
    ``ERROR_ALREADY_EXISTS``/``ERROR_FILE_EXISTS`` instead of overwriting.
  - ``os.replace`` is *never* used for these files, because it replaces.

  Metadata updates are the one exception: they run under an exclusive advisory
  lock (``msvcrt.locking`` on Windows, ``fcntl.flock`` on POSIX) and then use
  ``os.replace`` for the final swap, so readers never observe a half-written
  file.  The lock is released by the operating system if the process dies, and a
  second concurrent writer is rejected with :class:`RunConflictError` rather
  than made to wait.
* If serialisation, temporary-file creation, writing, ``fsync`` or publication
  fails, the temporary file is removed and no destination file is left behind;
  the exception is always surfaced (never swallowed).
* The parent directory is ``fsync``-ed after a successful publication on POSIX.
  Windows has no supported way to flush a directory handle from Python, so the
  rename is not directory-durable there; a power loss immediately after a write
  may lose the entry even though the write returned successfully.  This is the
  documented platform limitation of this layer.

Metadata schema (``schema_version`` 1)
--------------------------------------
=====================================  =========================================
``schema_version``                    1 (immutable)
``run_id``                            the directory name (immutable)
``status``                            CREATED | QUEUED | RUNNING | COMPLETED |
                                      FAILED | ABORTED | ABANDONED
``created_at`` / ``updated_at``       ``YYYY-MM-DDTHH:MM:SSZ`` (UTC)
``source``                            ``manual-ui``
``experimental``                      boolean; UI runs are not approved results
``request``                           what the user asked for (opaque JSON)
``effective_settings``                settings actually used (opaque JSON)
``dataset``                           dataset descriptor (opaque JSON)
``date_range``                        requested window (opaque JSON)
``summary``                           runner-produced summary dict, or null
``artifacts``                         ``{artifact name: relative filename}``
``error``                             failure text for FAILED runs, or null
=====================================  =========================================

``created_at``, ``run_id`` and ``schema_version`` are immutable; unknown keys and
unknown statuses are rejected so a typo can never become silent state.

Trade-side counts
-----------------
``summary.buy_trades`` and ``summary.sell_trades`` are derived only from closed
trade records. They are never inferred from pending orders, candidates,
evaluations or order events. Aborted runs report only the closed trades present
in the partial result and remain marked incomplete.

Event ledger
------------
``events.jsonl`` is an operational audit artifact, separate from the OOS
exposure ledger. Sequence order is the authoritative append order.
``event_time_utc`` records the supplied domain/simulation event time,
``recorded_at_utc`` records when the line was written, and
``event_time_basis`` distinguishes explicit event time from the writer's wall
clock fallback. This matters for historical replays, where queued/run-start
wall-clock timestamps may be later than simulated market timestamps.

"""

from __future__ import annotations

import errno
import json
import os
import re
import secrets
import sys
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Mapping

SCHEMA_VERSION = 1

META_FILENAME = "meta.json"
REPORT_FILENAME = "report.json"
TRADES_FILENAME = "trades.csv"
EQUITY_FILENAME = "equity.csv"
EVENTS_FILENAME = "events.jsonl"
TRADE_ANALYSIS_FILENAME = "trade_analysis.json"
LOCK_FILENAME = ".meta.lock"

#: JSON files this module is allowed to create (metadata goes through
#: ``create_run``/``update_run_meta`` so the schema stays enforceable).
WRITABLE_JSON_FILES = frozenset({REPORT_FILENAME, TRADE_ANALYSIS_FILENAME})
#: CSV files the runner may create through :meth:`RunStore.write_run_csv`.
WRITABLE_CSV_FILES = frozenset({TRADES_FILENAME, EQUITY_FILENAME})
#: Files this module is allowed to read as JSON.
READABLE_JSON_FILES = frozenset({META_FILENAME, REPORT_FILENAME, TRADE_ANALYSIS_FILENAME})
#: Every artifact the export/download path may serve.
READABLE_ARTIFACTS = frozenset(
    {META_FILENAME, REPORT_FILENAME, TRADES_FILENAME, EQUITY_FILENAME, EVENTS_FILENAME, TRADE_ANALYSIS_FILENAME}
)

STATUSES = frozenset(
    {
        "CREATED",
        "QUEUED",
        "RUNNING",
        "COMPLETED",
        "FAILED",
        "ABORTED",
        "ABANDONED",
    }
)
INITIAL_STATUS = "CREATED"

IMMUTABLE_META_KEYS = frozenset({"schema_version", "run_id", "created_at"})
META_KEYS = (
    "schema_version",
    "run_id",
    "status",
    "created_at",
    "updated_at",
    "source",
    "experimental",
    "request",
    "effective_settings",
    "dataset",
    "date_range",
    "summary",
    "artifacts",
    "error",
)
#: Metadata written after creation by research-governance bookkeeping. They are
#: allowed but never required, because historical records predate them.
EXTRA_META_KEYS = frozenset({"oos_exposure", "oos_exposure_error"})
_OPTIONAL_META_KEYS = frozenset(META_KEYS) - IMMUTABLE_META_KEYS - {"status", "updated_at"}

RUN_ID_TIMESTAMP_FORMAT = "%Y%m%dT%H%M%SZ"
#: ``20261122T150000Z-a1b2c3d4``: no separators, no dots, no drive letters.
RUN_ID_PATTERN = re.compile(r"^[0-9]{8}T[0-9]{6}Z-[0-9a-f]{8}$")
MAX_RUN_ID_ATTEMPTS = 64

_JSON_INDENT = 2
_LINK_UNSUPPORTED_ERRNOS = frozenset(
    value
    for value in (
        getattr(errno, "EPERM", None),
        getattr(errno, "EACCES", None),
        getattr(errno, "ENOTSUP", None),
        getattr(errno, "EOPNOTSUPP", None),
        getattr(errno, "EMLINK", None),
        getattr(errno, "EXDEV", None),
    )
    if value is not None
)
#: Windows: ERROR_INVALID_FUNCTION, ERROR_NOT_SAME_DEVICE, ERROR_NOT_SUPPORTED.
_LINK_UNSUPPORTED_WINERRORS = frozenset({1, 17, 50})
_WINDOWS_ALREADY_EXISTS = frozenset({80, 183})


# ---------------------------------------------------------------------------
# Errors
# ---------------------------------------------------------------------------


class StoreError(Exception):
    """Base class for every storage-layer failure.

    ``path`` is the file or directory the failure concerns (``None`` when the
    failure is not tied to one) and ``original`` keeps the low-level cause, so a
    caller never loses the underlying error.
    """

    def __init__(
        self,
        message: str = "",
        *,
        path: Path | str | None = None,
        original: BaseException | None = None,
    ) -> None:
        super().__init__(message)
        self.path = Path(path) if path is not None else None
        self.original = original


class InvalidRunIdError(StoreError, ValueError):
    """The supplied run id is not a well-formed, safe run id."""


class InvalidFilenameError(StoreError, ValueError):
    """The supplied filename is not one this layer may write or read."""


class InvalidMetadataError(StoreError, ValueError):
    """The supplied metadata is not valid for the schema."""


class RunNotFoundError(StoreError, LookupError):
    """No run directory exists for the supplied run id."""


class ArtifactNotFoundError(StoreError, LookupError):
    """The run exists but the requested file does not."""


class RunConflictError(StoreError):
    """A destination already exists, or another writer holds the metadata lock."""


class CorruptedRunError(StoreError):
    """A stored file exists but is not valid UTF-8 JSON."""


class RunIdExhaustedError(StoreError):
    """A fresh run id could not be reserved within the retry budget."""


class StoreWriteError(StoreError):
    """A write failed; ``original`` keeps the low-level cause."""


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------


def utc_now_iso() -> str:
    """Current UTC time as ``YYYY-MM-DDTHH:MM:SSZ``."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def generate_run_id(now: datetime | None = None) -> str:
    """A fresh, collision-resistant run id (UTC timestamp + 32 bits of entropy)."""
    moment = now if now is not None else datetime.now(timezone.utc)
    return f"{moment.strftime(RUN_ID_TIMESTAMP_FORMAT)}-{secrets.token_hex(4)}"


def validate_run_id(run_id: object) -> str:
    """Return ``run_id`` if it is safe to use as a single directory name."""
    if not isinstance(run_id, str):
        raise InvalidRunIdError(f"run id must be a string, got {type(run_id).__name__}")
    if not RUN_ID_PATTERN.fullmatch(run_id):
        raise InvalidRunIdError(
            f"invalid run id {run_id!r}: expected '{RUN_ID_TIMESTAMP_FORMAT}-<8 lowercase hex>'"
        )
    return run_id


def _validate_filename(filename: object, allowed: frozenset[str]) -> str:
    if not isinstance(filename, str) or not filename:
        raise InvalidFilenameError("filename must be a non-empty string")
    if filename in {".", ".."} or "/" in filename or "\\" in filename:
        raise InvalidFilenameError(f"invalid filename {filename!r}: path components are not allowed")
    if Path(filename).name != filename:
        raise InvalidFilenameError(f"invalid filename {filename!r}")
    if filename not in allowed:
        raise InvalidFilenameError(
            f"unsupported filename {filename!r}; this phase allows {sorted(allowed)}"
        )
    return filename


def _serialize_json(payload: Any) -> bytes:
    """Serialise before any file is touched, so a failure leaves nothing behind."""
    try:
        text = json.dumps(payload, indent=_JSON_INDENT, sort_keys=True, allow_nan=False)
    except (TypeError, ValueError) as exc:
        raise StoreWriteError(
            f"payload is not JSON-serialisable: {type(exc).__name__}: {exc}", original=exc
        ) from exc
    return f"{text}\n".encode("utf-8")


def _remove_quietly(path: Path) -> None:
    """Best-effort cleanup of a temporary file; never masks the real failure."""
    try:
        path.unlink()
    except OSError:
        pass


def _best_effort_dir_fsync(directory: Path) -> None:
    """``fsync`` the directory on POSIX; documented no-op on Windows.

    Windows cannot flush a directory handle through the standard library, so the
    publication is not directory-durable there.  A failure is intentionally
    ignored: the file is already published and raising here would report a
    successful write as failed.
    """
    if sys.platform == "win32":
        return
    try:
        fd = os.open(directory, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


# ---------------------------------------------------------------------------
# Atomic writers
# ---------------------------------------------------------------------------


def _create_temp_file(directory: Path, base_name: str) -> tuple[int, Path]:
    """Create an exclusively-created temporary file next to the destination."""
    for _ in range(16):
        candidate = directory / f".{base_name}.{secrets.token_hex(6)}.tmp"
        try:
            fd = os.open(
                candidate,
                os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_BINARY", 0),
                0o600,
            )
        except FileExistsError:
            continue
        except OSError as exc:
            raise StoreWriteError(
                f"could not create a temporary file in {directory}: "
                f"{type(exc).__name__}: {exc}",
                path=candidate,
                original=exc,
            ) from exc
        return fd, candidate
    raise StoreWriteError(
        f"could not reserve a temporary filename in {directory}", path=directory
    )


def _close_quietly(fd: int) -> None:
    try:
        os.close(fd)
    except OSError:
        pass


def _write_and_sync(fd: int, data: bytes, temp_path: Path) -> None:
    """Write the whole payload and flush it to disk; the caller owns ``fd``."""
    try:
        view = memoryview(data)
        while view:
            written = os.write(fd, view)
            if written <= 0:
                raise OSError(errno.EIO, "short write")
            view = view[written:]
        os.fsync(fd)
    except BaseException as exc:
        raise StoreWriteError(
            f"could not write {temp_path}: {type(exc).__name__}: {exc}",
            path=temp_path,
            original=exc,
        ) from exc


def _link_is_unsupported(exc: OSError) -> bool:
    if exc.errno in _LINK_UNSUPPORTED_ERRNOS:
        return True
    if sys.platform == "win32":
        return getattr(exc, "winerror", None) in _LINK_UNSUPPORTED_WINERRORS
    return False


def _publish_no_overwrite(temp_path: Path, destination: Path) -> None:
    """Publish ``temp_path`` as ``destination`` without ever replacing a file."""
    try:
        os.link(temp_path, destination)
        return
    except FileExistsError as exc:
        raise RunConflictError(
            f"{destination} already exists; refusing to overwrite it", path=destination
        ) from exc
    except OSError as exc:
        if not _link_is_unsupported(exc):
            raise StoreWriteError(
                f"could not publish {destination}: {type(exc).__name__}: {exc}",
                path=destination,
                original=exc,
            ) from exc

    if sys.platform == "win32":
        _publish_windows_exclusive(temp_path, destination)
        return
    raise StoreWriteError(
        f"cannot publish {destination} without overwriting: the filesystem at "
        f"{destination.parent} does not support hard links, and this platform has "
        "no portable no-replace rename. The write was refused rather than weakened.",
        path=destination,
    )


def _publish_windows_exclusive(temp_path: Path, destination: Path) -> None:
    """``MoveFileExW`` without ``MOVEFILE_REPLACE_EXISTING`` (Windows only)."""
    kernel32 = _kernel32()
    success = kernel32.MoveFileExW(str(temp_path), str(destination), 0)
    if success:
        return
    code = _get_last_error()
    if code in _WINDOWS_ALREADY_EXISTS:
        raise RunConflictError(
            f"{destination} already exists; refusing to overwrite it", path=destination
        )
    raise StoreWriteError(
        f"could not publish {destination}: MoveFileExW failed with Windows error {code}",
        path=destination,
    )


_KERNEL32: Any = None


def _kernel32() -> Any:
    global _KERNEL32
    if _KERNEL32 is None:
        import ctypes
        from ctypes import wintypes

        library = ctypes.WinDLL("kernel32", use_last_error=True)
        library.MoveFileExW.argtypes = [wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD]
        library.MoveFileExW.restype = wintypes.BOOL
        _KERNEL32 = library
    return _KERNEL32


def _get_last_error() -> int:
    import ctypes

    return ctypes.get_last_error()


def _publish_replace(temp_path: Path, destination: Path) -> None:
    """Atomic swap, used only for ``meta.json`` while the metadata lock is held."""
    try:
        os.replace(temp_path, destination)
    except OSError as exc:
        raise StoreWriteError(
            f"could not publish {destination}: {type(exc).__name__}: {exc}",
            path=destination,
            original=exc,
        ) from exc


def _write_json_file(destination: Path, payload: Any, *, replace: bool) -> Path:
    """Serialise, write to a temporary file, then publish atomically."""
    data = _serialize_json(payload)  # before any file exists
    return _write_bytes_file(destination, data, replace=replace)


def _write_bytes_file(destination: Path, data: bytes, *, replace: bool) -> Path:
    """Stage ``data`` in a temporary file and publish it atomically."""
    fd, temp_path = _create_temp_file(destination.parent, destination.name)
    try:
        _write_and_sync(fd, data, temp_path)
    except BaseException:
        # Close before unlinking: Windows refuses to delete an open file.
        _close_quietly(fd)
        _remove_quietly(temp_path)
        raise
    _close_quietly(fd)
    try:
        if replace:
            _publish_replace(temp_path, destination)
        else:
            _publish_no_overwrite(temp_path, destination)
    except BaseException:
        _remove_quietly(temp_path)
        raise
    _remove_quietly(temp_path)  # link-based publication leaves the temp name
    _best_effort_dir_fsync(destination.parent)
    return destination


class _MetaLock:
    """Exclusive, non-blocking advisory lock around a metadata update.

    The operating system releases the lock if the process dies, so a crash
    cannot leave a permanently stuck run.  A second writer is rejected with
    :class:`RunConflictError` instead of being made to wait.
    """

    def __init__(self, directory: Path) -> None:
        self.path = directory / LOCK_FILENAME
        self._fd: int | None = None
        self._release: Any = None

    def __enter__(self) -> "_MetaLock":
        try:
            fd = os.open(self.path, os.O_CREAT | os.O_RDWR, 0o600)
        except OSError as exc:
            raise StoreWriteError(
                f"could not open the metadata lock {self.path}: "
                f"{type(exc).__name__}: {exc}",
                path=self.path,
                original=exc,
            ) from exc
        try:
            if os.fstat(fd).st_size == 0:
                os.write(fd, b"0")
            os.lseek(fd, 0, os.SEEK_SET)
            if sys.platform == "win32":
                import msvcrt

                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                self._release = lambda: msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)  # type: ignore[attr-defined]
            else:
                import fcntl

                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                self._release = lambda: fcntl.flock(fd, fcntl.LOCK_UN)  # type: ignore[attr-defined]
        except OSError as exc:
            try:
                os.close(fd)
            except OSError:
                pass
            code = getattr(exc, "winerror", None)
            if exc.errno in {errno.EACCES, errno.EAGAIN, errno.EDEADLK} or code in {33, 36}:
                raise RunConflictError(
                    f"run metadata is being updated by another writer: {self.path}"
                ) from exc
            raise StoreWriteError(
                f"could not lock {self.path}: {type(exc).__name__}: {exc}",
                path=self.path,
                original=exc,
            ) from exc
        self._fd = fd
        return self

    def __exit__(self, *_exc_info: object) -> None:
        fd, self._fd = self._fd, None
        if fd is None:
            return
        if self._release is not None:
            try:
                self._release()
            except OSError:
                pass
            self._release = None
        try:
            os.close(fd)
        except OSError:
            pass


# ---------------------------------------------------------------------------
# Records
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class RunRecord:
    """What the storage layer knows about one run directory."""

    run_id: str
    directory: Path
    meta: Mapping[str, Any] | None
    status: str
    error: str | None = None
    has_report: bool = False

    @property
    def created_at(self) -> str | None:
        return None if self.meta is None else self.meta.get("created_at")  # type: ignore[return-value]

    @property
    def updated_at(self) -> str | None:
        return None if self.meta is None else self.meta.get("updated_at")  # type: ignore[return-value]

    def to_dict(self, *, include_meta: bool = True) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "run_id": self.run_id,
            "status": self.status,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "has_report": self.has_report,
            "error": self.error,
            "directory": str(self.directory),
        }
        if include_meta:
            payload["meta"] = None if self.meta is None else dict(self.meta)
        return payload


# ---------------------------------------------------------------------------
# Metadata validation
# ---------------------------------------------------------------------------


def _validate_meta(meta: object, *, run_id: str) -> dict[str, Any]:
    if not isinstance(meta, Mapping):
        raise InvalidMetadataError("metadata must be a mapping")
    document = dict(meta)

    unknown = sorted(set(document) - set(META_KEYS) - EXTRA_META_KEYS)
    if unknown:
        raise InvalidMetadataError(f"unknown metadata keys: {unknown}")
    missing = [key for key in META_KEYS if key not in document]
    if missing:
        raise InvalidMetadataError(f"missing metadata keys: {missing}")

    if document["schema_version"] != SCHEMA_VERSION:
        raise InvalidMetadataError(
            f"unsupported schema_version {document['schema_version']!r}"
        )
    if document["run_id"] != run_id:
        raise InvalidMetadataError(
            f"metadata run_id {document['run_id']!r} does not match {run_id!r}"
        )
    if document["status"] not in STATUSES:
        raise InvalidMetadataError(
            f"invalid status {document['status']!r}; allowed {sorted(STATUSES)}"
        )
    for key in ("created_at", "updated_at"):
        if not isinstance(document[key], str) or not document[key]:
            raise InvalidMetadataError(f"{key} must be a non-empty string")
    if not isinstance(document["source"], str) or not document["source"]:
        raise InvalidMetadataError("source must be a non-empty string")
    if not isinstance(document["experimental"], bool):
        raise InvalidMetadataError("experimental must be a boolean")
    artifacts = document["artifacts"]
    if not isinstance(artifacts, Mapping) or not all(
        isinstance(key, str) and isinstance(value, str) for key, value in artifacts.items()
    ):
        raise InvalidMetadataError("artifacts must map strings to relative filenames")
    if document["error"] is not None and not isinstance(document["error"], str):
        raise InvalidMetadataError("error must be a string or null")
    summary = document["summary"]
    if summary is not None and not isinstance(summary, Mapping):
        raise InvalidMetadataError("summary must be a mapping or null")
    return document


def _validate_updates(updates: object) -> dict[str, Any]:
    if not isinstance(updates, Mapping):
        raise InvalidMetadataError("metadata updates must be a mapping")
    changes = dict(updates)
    immutable = sorted(set(changes) & IMMUTABLE_META_KEYS)
    if immutable:
        raise InvalidMetadataError(f"immutable metadata keys: {immutable}")
    unknown = sorted(set(changes) - set(META_KEYS) - EXTRA_META_KEYS)
    if unknown:
        raise InvalidMetadataError(f"unknown metadata keys: {unknown}")
    if not set(changes) <= (_OPTIONAL_META_KEYS | {"status"} | EXTRA_META_KEYS):
        raise InvalidMetadataError("only mutable metadata keys may be updated")
    if "status" in changes and changes["status"] not in STATUSES:
        raise InvalidMetadataError(
            f"invalid status {changes['status']!r}; allowed {sorted(STATUSES)}"
        )
    if "experimental" in changes and not isinstance(changes["experimental"], bool):
        raise InvalidMetadataError("experimental must be a boolean")
    if "artifacts" in changes:
        artifacts = changes["artifacts"]
        if not isinstance(artifacts, Mapping) or not all(
            isinstance(key, str) and isinstance(value, str)
            for key, value in artifacts.items()
        ):
            raise InvalidMetadataError("artifacts must map strings to relative filenames")
    if "summary" in changes:
        summary = changes["summary"]
        if summary is not None and not isinstance(summary, Mapping):
            raise InvalidMetadataError("summary must be a mapping or null")
    if "error" in changes and changes["error"] is not None and not isinstance(
        changes["error"], str
    ):
        raise InvalidMetadataError("error must be a string or null")
    _serialize_json(changes)  # reject non-serialisable values before touching disk
    return changes


# ---------------------------------------------------------------------------
# Store
# ---------------------------------------------------------------------------


class RunStore:
    """Run directory storage rooted at ``root`` (default ``./web_runs``)."""

    def __init__(self, root: str | Path = "web_runs") -> None:
        self.root = Path(os.path.abspath(os.fspath(root)))

    # -- paths ------------------------------------------------------------

    def run_directory(self, run_id: object) -> Path:
        return self.root / validate_run_id(run_id)

    def _destination(self, run_id: object, filename: object, allowed: frozenset[str]) -> Path:
        valid_id = validate_run_id(run_id)
        valid_name = _validate_filename(filename, allowed)
        run_dir = self.root / valid_id
        destination = run_dir / valid_name
        try:
            if destination.parent.resolve() != run_dir.resolve():
                raise InvalidFilenameError(
                    f"{valid_name!r} does not stay inside {run_dir}"
                )
        except OSError as exc:  # pragma: no cover - defensive
            raise InvalidFilenameError(f"cannot resolve {destination}: {exc}") from exc
        return destination

    def _require_run_directory(self, run_id: str) -> Path:
        directory = self.root / run_id
        if not directory.is_dir():
            raise RunNotFoundError(f"no run directory for {run_id}: {directory}")
        return directory

    # -- creation ---------------------------------------------------------

    def create_run(
        self,
        *,
        source: str = "manual-ui",
        experimental: bool = True,
        request: Any = None,
        effective_settings: Any = None,
        dataset: Any = None,
        date_range: Any = None,
        summary: Any = None,
        artifacts: Mapping[str, str] | None = None,
        error: str | None = None,
    ) -> RunRecord:
        """Reserve a fresh run directory and write its ``meta.json``.

        The directory is reserved with ``os.mkdir`` (atomic, cross-process safe);
        an existing directory is never reused.  If the metadata write fails the
        freshly created directory is removed again, so a failed creation leaves
        no half-run behind.
        """
        try:
            self.root.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise StoreWriteError(
                f"could not create the run root {self.root}: "
                f"{type(exc).__name__}: {exc}",
                path=self.root,
                original=exc,
            ) from exc

        for _attempt in range(MAX_RUN_ID_ATTEMPTS):
            run_id = generate_run_id()
            directory = self.root / run_id
            try:
                os.mkdir(directory)
            except FileExistsError:
                continue
            except OSError as exc:
                raise StoreWriteError(
                    f"could not reserve the run directory {directory}: "
                    f"{type(exc).__name__}: {exc}",
                    path=directory,
                    original=exc,
                ) from exc

            try:
                meta = _new_meta(
                    run_id,
                    source=source,
                    experimental=experimental,
                    request=request,
                    effective_settings=effective_settings,
                    dataset=dataset,
                    date_range=date_range,
                    summary=summary,
                    artifacts=dict(artifacts or {}),
                    error=error,
                )
                document = _validate_meta(meta, run_id=run_id)
                _write_json_file(directory / META_FILENAME, document, replace=False)
            except BaseException:
                self._remove_new_run_directory(directory)
                raise
            return RunRecord(
                run_id=run_id,
                directory=directory,
                meta=document,
                status=str(document["status"]),
            )

        raise RunIdExhaustedError(
            f"could not reserve a unique run id in {MAX_RUN_ID_ATTEMPTS} attempts"
        )

    @staticmethod
    def _remove_new_run_directory(directory: Path) -> None:
        for leftover in (META_FILENAME, LOCK_FILENAME):
            _remove_quietly(directory / leftover)
        try:
            directory.rmdir()
        except OSError:
            pass

    # -- JSON artifacts ---------------------------------------------------

    def write_run_json(self, run_id: object, filename: object, data: Any) -> Path:
        """Write a run JSON artifact **once**; never replace an existing file."""
        destination = self._destination(run_id, filename, WRITABLE_JSON_FILES)
        self._require_run_directory(validate_run_id(run_id))
        return _write_json_file(destination, data, replace=False)

    def write_run_csv(self, run_id: object, filename: object, text: str) -> Path:
        """Write ``trades.csv``/``equity.csv`` **once**, UTF-8, never overwriting."""
        destination = self._destination(run_id, filename, WRITABLE_CSV_FILES)
        self._require_run_directory(validate_run_id(run_id))
        if not isinstance(text, str):
            raise StoreWriteError(
                f"CSV content must be text, got {type(text).__name__}", path=destination
            )
        try:
            data = text.encode("utf-8")
        except UnicodeEncodeError as exc:  # pragma: no cover - defensive
            raise StoreWriteError(
                f"CSV content is not encodable as UTF-8: {exc}",
                path=destination,
                original=exc,
            ) from exc
        return _write_bytes_file(destination, data, replace=False)

    def read_run_artifact(self, run_id: object, filename: object) -> bytes:
        """Raw bytes of one stored artifact, restricted to an allowlist."""
        destination = self._destination(run_id, filename, READABLE_ARTIFACTS)
        self._require_run_directory(validate_run_id(run_id))
        if not destination.is_file():
            raise ArtifactNotFoundError(
                f"no {destination.name} in run {run_id}: {destination}"
            )
        try:
            return destination.read_bytes()
        except OSError as exc:
            raise StoreWriteError(
                f"could not read {destination}: {type(exc).__name__}: {exc}",
                path=destination,
                original=exc,
            ) from exc

    def has_artifact(self, run_id: object, filename: object) -> bool:
        """True when the artifact exists (no exception for a missing file)."""
        try:
            destination = self._destination(run_id, filename, READABLE_ARTIFACTS)
        except (InvalidRunIdError, InvalidFilenameError):
            return False
        return destination.is_file()

    def read_run_json(self, run_id: object, filename: object) -> Any:
        """Read a run JSON artifact; distinguishes missing from corrupted."""
        destination = self._destination(run_id, filename, READABLE_JSON_FILES)
        self._require_run_directory(validate_run_id(run_id))
        if not destination.is_file():
            raise ArtifactNotFoundError(f"no {destination.name} in run {run_id}: {destination}")
        try:
            text = destination.read_text(encoding="utf-8")
        except OSError as exc:
            raise StoreWriteError(
                f"could not read {destination}: {type(exc).__name__}: {exc}",
                path=destination,
                original=exc,
            ) from exc
        except UnicodeDecodeError as exc:
            raise CorruptedRunError(
                f"{destination} is not valid UTF-8: {exc}", path=destination, original=exc
            ) from exc
        try:
            return json.loads(text)
        except json.JSONDecodeError as exc:
            raise CorruptedRunError(
                f"{destination} is not valid JSON: {exc}", path=destination, original=exc
            ) from exc

    # -- metadata ---------------------------------------------------------

    def read_run_meta(self, run_id: object) -> dict[str, Any]:
        document = self.read_run_json(run_id, META_FILENAME)
        if not isinstance(document, dict):
            raise CorruptedRunError(
                f"meta.json for {run_id} is not a JSON object",
                path=self.root / validate_run_id(run_id) / META_FILENAME,
            )
        return document

    def update_run_meta(self, run_id: object, updates: Mapping[str, Any]) -> dict[str, Any]:
        """Merge ``updates`` into ``meta.json`` under an exclusive lock.

        Every key that is not named in ``updates`` keeps its value; ``updated_at``
        is always refreshed.  The write is staged in a temporary file and swapped
        in atomically, so a reader never sees a partial document and a failed
        update leaves the previous metadata untouched.

        Contract: two concurrent updates do not silently overwrite each other —
        the second one is rejected with :class:`RunConflictError` and the caller
        must re-read and retry.
        """
        valid_id = validate_run_id(run_id)
        changes = _validate_updates(updates)
        directory = self._require_run_directory(valid_id)

        with _MetaLock(directory):
            current = self.read_run_meta(valid_id)
            merged = dict(current)
            merged.update(changes)
            merged["updated_at"] = utc_now_iso()
            document = _validate_meta(merged, run_id=valid_id)
            _write_json_file(directory / META_FILENAME, document, replace=True)
        return document

    # -- lookup -----------------------------------------------------------

    def get_run(self, run_id: object) -> RunRecord:
        """Return the record for one run, including incomplete/corrupted state."""
        valid_id = validate_run_id(run_id)
        directory = self._require_run_directory(valid_id)
        has_report = (directory / REPORT_FILENAME).is_file()
        try:
            meta = self.read_run_meta(valid_id)
        except CorruptedRunError as exc:
            return RunRecord(
                run_id=valid_id,
                directory=directory,
                meta=None,
                status="CORRUPTED",
                error=str(exc),
                has_report=has_report,
            )
        except ArtifactNotFoundError as exc:
            return RunRecord(
                run_id=valid_id,
                directory=directory,
                meta=None,
                status="INCOMPLETE",
                error=str(exc),
                has_report=has_report,
            )
        return RunRecord(
            run_id=valid_id,
            directory=directory,
            meta=meta,
            status=str(meta.get("status", "UNKNOWN")),
            has_report=has_report,
        )

    def list_runs(self, *, limit: int | None = None) -> list[RunRecord]:
        """List every run directory, newest first.

        Non-run entries (the ``.gitkeep`` file, temporary directories) are
        skipped.  A run whose metadata is missing or corrupted is still listed,
        with status ``INCOMPLETE`` / ``CORRUPTED`` and an explanatory error, so
        history never silently loses a run.
        """
        if not self.root.is_dir():
            return []
        records: list[RunRecord] = []
        for entry in sorted(self.root.iterdir()):
            if not entry.is_dir() or not RUN_ID_PATTERN.fullmatch(entry.name):
                continue
            records.append(self.get_run(entry.name))
        records.sort(key=lambda record: (record.updated_at or "", record.run_id), reverse=True)
        if limit is not None:
            return records[:limit]
        return records


def _new_meta(
    run_id: str,
    *,
    source: str,
    experimental: bool,
    request: Any,
    effective_settings: Any,
    dataset: Any,
    date_range: Any,
    summary: Any,
    artifacts: Mapping[str, str],
    error: str | None = None,
) -> dict[str, Any]:
    now = utc_now_iso()
    return {
        "schema_version": SCHEMA_VERSION,
        "run_id": run_id,
        "status": INITIAL_STATUS,
        "created_at": now,
        "updated_at": now,
        "source": source,
        "experimental": experimental,
        "request": request,
        "effective_settings": effective_settings,
        "dataset": dataset,
        "date_range": date_range,
        "summary": summary,
        "artifacts": dict(artifacts),
        "error": error,
    }
