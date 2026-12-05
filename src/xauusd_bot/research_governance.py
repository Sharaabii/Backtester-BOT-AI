"""Append-only research exposure log for configured OOS windows.

This is a transparency control, not a lock: it records whenever a run overlaps
configured OOS dates so repeated inspection/selection is visible to the user.
"""
from __future__ import annotations

from contextlib import contextmanager
import hashlib
import json
import os
import secrets
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _settings_hash(settings: Mapping[str, Any]) -> str:
    payload = json.dumps(settings, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _source_tree_sha256(root: Path) -> str:
    digest = hashlib.sha256()
    if not root.is_dir():
        return ""
    for item in sorted(root.rglob("*.py")):
        digest.update(item.relative_to(root).as_posix().encode("utf-8"))
        digest.update(b"\0")
        digest.update(bytes.fromhex(_sha256_file(item)))
    return digest.hexdigest()


def build_run_provenance(
    *,
    dataset_path: str | Path,
    source_root: str | Path,
    effective_settings: Mapping[str, Any],
    engine_mode: str = "streaming_csv_replay",
    entry_candle_policy: str = "conservative_no_entry_candle_tp",
) -> dict[str, Any]:
    """Fingerprint the immutable inputs that determine a historical run."""
    dataset = Path(dataset_path)
    if not dataset.is_file():
        raise FileNotFoundError(f"run dataset does not exist: {dataset}")
    source = Path(source_root)
    if not source.is_dir():
        raise FileNotFoundError(f"engine source directory does not exist: {source}")
    return {
        "dataset_path_name": dataset.name,
        "dataset_sha256": _sha256_file(dataset),
        "source_sha256": _source_tree_sha256(source),
        "effective_settings_sha256": _settings_hash(effective_settings),
        "engine_mode": engine_mode,
        "entry_candle_policy": entry_candle_policy,
    }


def _read_records_unlocked(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    records: list[dict[str, Any]] = []
    with path.open("r", encoding="utf-8") as handle:
        for line_number, line in enumerate(handle, start=1):
            if not line.strip():
                continue
            try:
                item = json.loads(line)
            except json.JSONDecodeError as exc:
                raise ValueError(f"OOS exposure log is malformed at line {line_number}") from exc
            if not isinstance(item, dict):
                raise ValueError(f"OOS exposure log line {line_number} is not an object")
            records.append(item)
    return records


def _lock_path(path: Path) -> Path:
    return path.with_name(path.name + ".lock")


@contextmanager
def _exclusive_lock(path: Path):
    """Small cross-platform advisory lock using a separate lock file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+b") as handle:
        if os.name == "nt":
            import msvcrt
            handle.seek(0, os.SEEK_END)
            if handle.tell() == 0:
                handle.write(b"0")
                handle.flush()
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_LOCK, 1)
            try:
                yield
            finally:
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def read_oos_exposures(path: str | Path) -> list[dict[str, Any]]:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    with _exclusive_lock(_lock_path(target)):
        return _read_records_unlocked(target)


def append_oos_exposure(
    path: str | Path,
    *,
    source: str,
    run_id: str,
    period: str,
    start: str,
    end: str,
    dataset_path: str | Path | None,
    effective_settings: Mapping[str, Any],
    source_root: str | Path | None = None,
    metadata: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Record one OOS evaluation; never blocks the run or restricts future use."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    with _exclusive_lock(_lock_path(target)):
        existing = _read_records_unlocked(target)
        dataset_hash = None
        if dataset_path is not None:
            candidate = Path(dataset_path)
            if candidate.is_file():
                dataset_hash = _sha256_file(candidate)
        source_hash = None
        if source_root is not None:
            root = Path(source_root)
            digest = hashlib.sha256()
            if root.is_dir():
                for item in sorted(root.rglob("*.py")):
                    digest.update(item.relative_to(root).as_posix().encode("utf-8"))
                    digest.update(b"\0")
                    digest.update(bytes.fromhex(_sha256_file(item)))
                source_hash = digest.hexdigest()
        record: dict[str, Any] = {
            "event_id": secrets.token_hex(12),
            "recorded_at_utc": datetime.now(timezone.utc).isoformat(),
            "source": source,
            "run_id": run_id,
            "period": period,
            "start": start,
            "end": end,
            "prior_exposure_count": len(existing),
            "dataset_path_name": Path(dataset_path).name if dataset_path is not None else None,
            "dataset_sha256": dataset_hash,
            "source_sha256": source_hash,
            "effective_settings_sha256": _settings_hash(effective_settings),
            "metadata": dict(metadata or {}),
            "warning": (
                "OOS results have been exposed to a user/process. Repeated inspection "
                "or parameter changes based on these results can compromise independent OOS evidence."
            ),
        }
        payload = (json.dumps(record, sort_keys=True, ensure_ascii=False) + "\n").encode("utf-8")
        fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        try:
            written = os.write(fd, payload)
            if written != len(payload):
                raise OSError("short write while appending OOS exposure record")
            os.fsync(fd)
        finally:
            os.close(fd)
        return record
