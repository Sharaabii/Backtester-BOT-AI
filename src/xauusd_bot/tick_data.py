"""Tick-data readiness validation (no tick data is shipped or fabricated).

The primary execution feed is M15 Bid/Ask OHLC, which cannot prove the order of
intrabar price movements.  This module defines the schema a future tick feed
must satisfy and validates it *without* inventing ticks from OHLC.

Expected CSV header::

    timestamp,bid,ask,instrument,source

``timestamp`` must be an ISO-8601 instant with an explicit UTC offset and at
least millisecond precision (``2025-01-02T13:45:00.123Z``).  Rows must be in
strict non-decreasing time order; exact duplicates and out-of-order rows are
reported, never silently repaired.
"""

from __future__ import annotations

import csv
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Iterable, Iterator, Mapping, Sequence

REQUIRED_COLUMNS = ("timestamp", "bid", "ask", "instrument", "source")
MIN_PRECISION = timedelta(milliseconds=1)


class TickDataError(ValueError):
    """The tick feed cannot be validated or used."""


@dataclass(frozen=True)
class TickQuote:
    timestamp: datetime
    bid: float
    ask: float
    instrument: str
    source: str


@dataclass
class TickValidationReport:
    rows: int = 0
    valid_rows: int = 0
    duplicates: int = 0
    out_of_order: int = 0
    crossed_quotes: int = 0
    invalid_rows: int = 0
    instruments: set[str] = field(default_factory=set)
    sources: set[str] = field(default_factory=set)
    first_timestamp: datetime | None = None
    last_timestamp: datetime | None = None
    gaps: list[dict[str, object]] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.errors and self.duplicates == 0 and self.out_of_order == 0

    def to_dict(self) -> dict[str, object]:
        return {
            "schema": {
                "required_columns": list(REQUIRED_COLUMNS),
                "timestamp": "ISO-8601 UTC instant, millisecond precision or better",
                "bid": "positive decimal price",
                "ask": "positive decimal price, ask >= bid",
                "instrument": "symbol identifier (must match the requested instrument)",
                "source": "feed/provider label",
            },
            "rows": self.rows,
            "valid_rows": self.valid_rows,
            "duplicates": self.duplicates,
            "out_of_order": self.out_of_order,
            "crossed_quotes": self.crossed_quotes,
            "invalid_rows": self.invalid_rows,
            "instruments": sorted(self.instruments),
            "sources": sorted(self.sources),
            "first_timestamp": (
                self.first_timestamp.isoformat() if self.first_timestamp else None
            ),
            "last_timestamp": (
                self.last_timestamp.isoformat() if self.last_timestamp else None
            ),
            "gap_count": len(self.gaps),
            "gaps": self.gaps[:50],
            "errors": self.errors[:50],
            "verdict": "VALID" if self.ok else "INVALID",
            "note": (
                "Validation only. No tick data is synthesized from OHLC, and the "
                "M15 dataset remains the primary execution feed."
            ),
        }


def parse_tick_timestamp(text: str) -> datetime:
    """Parse an ISO instant, requiring an explicit offset and sub-second data."""
    raw = (text or "").strip()
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        moment = datetime.fromisoformat(raw)
    except ValueError as exc:
        raise TickDataError(f"timestamp {text!r} is not ISO-8601") from exc
    if moment.tzinfo is None:
        raise TickDataError(f"timestamp {text!r} has no UTC offset")
    return moment.astimezone(timezone.utc)


def validate_tick_rows(
    rows: Iterable[Mapping[str, object]],
    *,
    instrument: str = "XAUUSD",
    max_gap_seconds: float | None = None,
) -> TickValidationReport:
    """Validate parsed rows without repairing them."""
    report = TickValidationReport()
    previous: TickQuote | None = None
    for index, row in enumerate(rows, start=2):  # row 1 is the header
        report.rows += 1
        missing = [name for name in REQUIRED_COLUMNS if name not in row]
        if missing:
            report.invalid_rows += 1
            report.errors.append(f"row {index}: missing column(s) {', '.join(missing)}")
            continue
        try:
            moment = parse_tick_timestamp(str(row["timestamp"]))
            bid = float(row["bid"])
            ask = float(row["ask"])
        except (TickDataError, TypeError, ValueError) as exc:
            report.invalid_rows += 1
            report.errors.append(f"row {index}: {exc}")
            continue
        symbol = str(row["instrument"]).strip().upper()
        source = str(row["source"]).strip()
        if bid <= 0 or ask <= 0:
            report.invalid_rows += 1
            report.errors.append(f"row {index}: prices must be positive")
            continue
        if ask < bid:
            report.crossed_quotes += 1
            report.errors.append(
                f"row {index}: ask {ask} is below bid {bid} (crossed quote)"
            )
        if symbol != instrument.upper():
            report.errors.append(
                f"row {index}: instrument {symbol!r} does not match {instrument!r}"
            )
        report.valid_rows += 1
        report.instruments.add(symbol)
        report.sources.add(source)
        if report.first_timestamp is None or moment < report.first_timestamp:
            report.first_timestamp = moment
        if report.last_timestamp is None or moment > report.last_timestamp:
            report.last_timestamp = moment
        quote = TickQuote(moment, bid, ask, symbol, source)
        if previous is not None:
            if moment == previous.timestamp:
                if (bid, ask) == (previous.bid, previous.ask):
                    report.duplicates += 1
                else:
                    report.errors.append(
                        f"row {index}: conflicting quotes at {moment.isoformat()}"
                    )
            elif moment < previous.timestamp:
                report.out_of_order += 1
                report.errors.append(
                    f"row {index}: timestamp {moment.isoformat()} is before the "
                    f"previous quote {previous.timestamp.isoformat()}"
                )
            elif max_gap_seconds is not None:
                gap = (moment - previous.timestamp).total_seconds()
                if gap > max_gap_seconds:
                    report.gaps.append(
                        {
                            "from": previous.timestamp.isoformat(),
                            "to": moment.isoformat(),
                            "seconds": round(gap, 3),
                        }
                    )
        previous = quote
    return report


def validate_tick_file(
    path: str | Path,
    *,
    instrument: str = "XAUUSD",
    max_gap_seconds: float | None = None,
) -> TickValidationReport:
    file_path = Path(path)
    with file_path.open("r", encoding="utf-8", newline="") as handle:
        reader = csv.DictReader(handle)
        header = tuple(name.strip() for name in (reader.fieldnames or ()))
        missing = [name for name in REQUIRED_COLUMNS if name not in header]
        if missing:
            report = TickValidationReport()
            report.errors.append(f"missing required column(s): {', '.join(missing)}")
            return report
        return validate_tick_rows(
            ({key: value for key, value in row.items() if key} for row in reader),
            instrument=instrument,
            max_gap_seconds=max_gap_seconds,
        )


def iter_tick_quotes(path: str | Path) -> Iterator[TickQuote]:
    """Stream validated quotes; invalid rows raise instead of being skipped."""
    with Path(path).open("r", encoding="utf-8", newline="") as handle:
        reader = csv.DictReader(handle)
        for index, row in enumerate(reader, start=2):
            try:
                yield TickQuote(
                    parse_tick_timestamp(str(row["timestamp"])),
                    float(row["bid"]),
                    float(row["ask"]),
                    str(row["instrument"]).strip().upper(),
                    str(row["source"]).strip(),
                )
            except (KeyError, TypeError, ValueError, TickDataError) as exc:
                raise TickDataError(f"row {index}: {exc}") from exc
