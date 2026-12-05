"""Local Web UI support package.

``store`` owns where run data lives and how it is written (stdlib only, no
engine import).  ``runner`` adapts the existing backtest engine into a single
controlled background job.  ``server`` exposes a localhost-only JSON API and the
static front-end.  Nothing here re-implements strategy or execution logic.
"""

from __future__ import annotations

from .store import (
    EQUITY_FILENAME,
    EVENTS_FILENAME,
    IMMUTABLE_META_KEYS,
    INITIAL_STATUS,
    LOCK_FILENAME,
    MAX_RUN_ID_ATTEMPTS,
    META_FILENAME,
    META_KEYS,
    READABLE_ARTIFACTS,
    READABLE_JSON_FILES,
    REPORT_FILENAME,
    TRADES_FILENAME,
    WRITABLE_CSV_FILES,
    RUN_ID_PATTERN,
    SCHEMA_VERSION,
    STATUSES,
    WRITABLE_JSON_FILES,
    ArtifactNotFoundError,
    CorruptedRunError,
    InvalidFilenameError,
    InvalidMetadataError,
    InvalidRunIdError,
    RunConflictError,
    RunIdExhaustedError,
    RunNotFoundError,
    RunRecord,
    RunStore,
    StoreError,
    StoreWriteError,
    generate_run_id,
    utc_now_iso,
    validate_run_id,
)

__all__ = [
    "EQUITY_FILENAME",
    "EVENTS_FILENAME",
    "IMMUTABLE_META_KEYS",
    "INITIAL_STATUS",
    "LOCK_FILENAME",
    "MAX_RUN_ID_ATTEMPTS",
    "META_FILENAME",
    "META_KEYS",
    "READABLE_ARTIFACTS",
    "READABLE_JSON_FILES",
    "REPORT_FILENAME",
    "TRADES_FILENAME",
    "WRITABLE_CSV_FILES",
    "RUN_ID_PATTERN",
    "SCHEMA_VERSION",
    "STATUSES",
    "WRITABLE_JSON_FILES",
    "ArtifactNotFoundError",
    "CorruptedRunError",
    "InvalidFilenameError",
    "InvalidMetadataError",
    "InvalidRunIdError",
    "RunConflictError",
    "RunIdExhaustedError",
    "RunNotFoundError",
    "RunRecord",
    "RunStore",
    "StoreError",
    "StoreWriteError",
    "generate_run_id",
    "utc_now_iso",
    "validate_run_id",
]
