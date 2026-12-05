"""Native Monthly/Weekly candle sources for strategy reference levels.

The strategy's reference lines must be derived from the native timeframe file:
``XAUUSD_1M.csv`` for Monthly and ``XAUUSD_1W.csv`` for Weekly.  The intraday
execution feed is not used to aggregate or reconstruct either timeframe.

All source timestamps are normalized to naive UTC internally.  A candle is
published only when its calendar period end is <= the current replay clock.
This preserves causal replay even though the historical CSVs are loaded ahead
of time for efficient random-free sequential publication.
"""

from __future__ import annotations

import csv
import hashlib
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Iterable

from .levels import LevelSet, compute_levels
from .market_data import (
    BidAskCandle,
    Candle,
    MarketDataError,
    Timeframe,
    as_candle,
    period_end,
    period_start,
)
from .streaming import validate_candle


class PeriodSourceError(MarketDataError):
    """Native period-source data is missing, malformed, or misaligned."""


_EXPECTED_HEADER = (
    "timestamp",
    "bid_open",
    "bid_high",
    "bid_low",
    "bid_close",
    "bid_volume",
    "ask_open",
    "ask_high",
    "ask_low",
    "ask_close",
    "ask_volume",
    "spread_close",
)


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _normalize_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value
    offset = value.utcoffset()
    return value.replace(tzinfo=None) if offset is None else value.replace(tzinfo=None) - offset


def _validate_file_order(path: Path) -> int:
    """Validate the raw timestamp order before the shared provider sorts rows."""
    previous: datetime | None = None
    count = 0
    try:
        with path.open("r", encoding="utf-8", newline="") as handle:
            reader = csv.reader(handle)
            header = next(reader, None)
            if tuple(cell.strip() for cell in (header or ())) != _EXPECTED_HEADER:
                raise PeriodSourceError(
                    f"{path}: expected the exact 12-column Bid/Ask header for native period data"
                )
            for row_number, row in enumerate(reader, start=2):
                if not row or not any(cell.strip() for cell in row):
                    continue
                if len(row) != 12:
                    raise PeriodSourceError(
                        f"{path}:{row_number}: expected 12 columns, found {len(row)}"
                    )
                try:
                    stamp = _normalize_utc(datetime.fromisoformat(row[0].strip()))
                except ValueError as exc:
                    raise PeriodSourceError(
                        f"{path}:{row_number}: invalid timestamp {row[0]!r}"
                    ) from exc
                if previous is not None and stamp <= previous:
                    kind = "duplicate" if stamp == previous else "out-of-order"
                    raise PeriodSourceError(
                        f"{path}:{row_number}: {kind} timestamp {stamp.isoformat(sep=' ')}"
                    )
                previous = stamp
                count += 1
    except OSError as exc:
        raise PeriodSourceError(f"cannot read native period file {path}: {exc}") from exc
    if count == 0:
        raise PeriodSourceError(f"native period file is empty: {path}")
    return count


def load_native_period_candles(
    path: str | Path,
    timeframe: Timeframe,
) -> list[BidAskCandle]:
    """Load and validate one native Bid/Ask Monthly or Weekly dataset."""
    from .market_data import CsvBidAskProvider

    if timeframe not in (Timeframe.MONTHLY, Timeframe.WEEKLY):
        raise ValueError("native period files must be MONTHLY or WEEKLY")
    source = Path(path)
    if not source.is_file():
        raise PeriodSourceError(f"native {timeframe.value} source not found: {source}")
    raw_count = _validate_file_order(source)
    try:
        candles = CsvBidAskProvider(source).candles()
    except MarketDataError as exc:
        raise PeriodSourceError(f"invalid native {timeframe.value} source {source}: {exc}") from exc
    if len(candles) != raw_count:
        raise PeriodSourceError(
            f"{source}: parsed {len(candles)} candles but raw file contains {raw_count} rows"
        )

    previous_end: datetime | None = None
    for index, candle in enumerate(candles, start=2):
        validate_candle(candle, row_number=index, validate_shape=True)
        expected_open = period_start(timeframe, candle.open_time)
        if candle.open_time != expected_open:
            raise PeriodSourceError(
                f"{source}:{index}: {timeframe.value} candle must open at its UTC period boundary "
                f"{expected_open.isoformat(sep=' ')}, got {candle.open_time.isoformat(sep=' ')}"
            )
        if previous_end is not None and candle.open_time != previous_end:
            raise PeriodSourceError(
                f"{source}:{index}: missing or overlapping {timeframe.value} period; "
                f"expected {previous_end.isoformat(sep=' ')}, got {candle.open_time.isoformat(sep=' ')}"
            )
        previous_end = period_end(timeframe, candle.open_time)
    return candles


@dataclass(frozen=True)
class CompletedPeriodCandle:
    """One validated native period candle published after its period closes."""

    timeframe: Timeframe
    candle: BidAskCandle
    available_at: datetime
    source_path: str
    source_sha256: str


class NativePeriodCandleFeed:
    """Read and causally publish native Monthly/Weekly candle data.

    This is the data-system boundary: it validates the two native CSV sources
    and emits completed Bid/Ask candles. It does not calculate trading levels.
    """

    def __init__(
        self,
        monthly_path: str | Path,
        weekly_path: str | Path,
        instrument: str = "XAUUSD",
    ) -> None:
        self.monthly_path = Path(monthly_path)
        self.weekly_path = Path(weekly_path)
        self.instrument = instrument
        monthly = load_native_period_candles(self.monthly_path, Timeframe.MONTHLY)
        weekly = load_native_period_candles(self.weekly_path, Timeframe.WEEKLY)
        monthly_hash = _sha256(self.monthly_path)
        weekly_hash = _sha256(self.weekly_path)
        self._events: dict[Timeframe, list[CompletedPeriodCandle]] = {
            Timeframe.MONTHLY: [
                CompletedPeriodCandle(
                    timeframe=Timeframe.MONTHLY,
                    candle=candle,
                    available_at=period_end(Timeframe.MONTHLY, candle.open_time),
                    source_path=str(self.monthly_path),
                    source_sha256=monthly_hash,
                )
                for candle in monthly
            ],
            Timeframe.WEEKLY: [
                CompletedPeriodCandle(
                    timeframe=Timeframe.WEEKLY,
                    candle=candle,
                    available_at=period_end(Timeframe.WEEKLY, candle.open_time),
                    source_path=str(self.weekly_path),
                    source_sha256=weekly_hash,
                )
                for candle in weekly
            ],
        }
        self._index = {Timeframe.MONTHLY: 0, Timeframe.WEEKLY: 0}
        self._published: dict[Timeframe, CompletedPeriodCandle | None] = {
            Timeframe.MONTHLY: None,
            Timeframe.WEEKLY: None,
        }
        self._last_advance: datetime | None = None
        self.published_count = {"MONTHLY": 0, "WEEKLY": 0}
        self.metadata = {
            "source_mode": "native_timeframe_candle_files",
            "timestamp_timezone": "UTC",
            "monthly": self._source_metadata(
                self.monthly_path, monthly, Timeframe.MONTHLY, monthly_hash
            ),
            "weekly": self._source_metadata(
                self.weekly_path, weekly, Timeframe.WEEKLY, weekly_hash
            ),
        }

    @staticmethod
    def _source_metadata(
        path: Path,
        candles: list[BidAskCandle],
        timeframe: Timeframe,
        sha256: str,
    ) -> dict[str, object]:
        return {
            "timeframe": timeframe.value,
            "path": str(path),
            "sha256": sha256,
            "bars": len(candles),
            "first_period": candles[0].open_time.isoformat(sep=" "),
            "last_period": candles[-1].open_time.isoformat(sep=" "),
            "first_available_at": period_end(timeframe, candles[0].open_time).isoformat(sep=" "),
            "last_available_at": period_end(timeframe, candles[-1].open_time).isoformat(sep=" "),
        }

    def advance_to(self, when: datetime) -> tuple[CompletedPeriodCandle, ...]:
        """Emit each native candle whose exclusive period end is <= ``when``."""
        moment = _normalize_utc(when)
        if self._last_advance is not None and moment < self._last_advance:
            raise PeriodSourceError(
                f"native candle feed clock moved backwards: {moment} < {self._last_advance}"
            )
        self._last_advance = moment
        emitted: list[CompletedPeriodCandle] = []
        for timeframe in (Timeframe.MONTHLY, Timeframe.WEEKLY):
            events = self._events[timeframe]
            index = self._index[timeframe]
            while index < len(events) and events[index].available_at <= moment:
                event = events[index]
                self._published[timeframe] = event
                emitted.append(event)
                index += 1
                self.published_count[timeframe.value] += 1
            self._index[timeframe] = index
        emitted.sort(
            key=lambda event: (
                event.available_at,
                0 if event.timeframe is Timeframe.MONTHLY else 1,
            )
        )
        return tuple(emitted)

    def latest(self) -> tuple[CompletedPeriodCandle | None, CompletedPeriodCandle | None]:
        return self._published[Timeframe.MONTHLY], self._published[Timeframe.WEEKLY]

    def to_dict(self) -> dict[str, object]:
        monthly, weekly = self.latest()
        return {
            "metadata": self.metadata,
            "published": dict(self.published_count),
            "active_monthly_period": (
                monthly.candle.open_time.strftime("%Y-%m") if monthly else None
            ),
            "active_weekly_period": (
                weekly.candle.open_time.strftime("%G-W%V") if weekly else None
            ),
        }


@dataclass(frozen=True)
class _PublishedLevel:
    available_at: datetime
    level_set: LevelSet


class NativePeriodLevelFeed:
    """Legacy convenience adapter that combines native candle and level feeds.

    The active modular replay uses ``NativePeriodCandleFeed`` in the Data
    System and ``NumericLineGenerationSystem`` separately. This adapter stays
    for backwards-compatible direct library callers and existing tests.
    """

    def __init__(
        self,
        monthly_path: str | Path,
        weekly_path: str | Path,
        instrument: str = "XAUUSD",
    ) -> None:
        self.monthly_path = Path(monthly_path)
        self.weekly_path = Path(weekly_path)
        self.instrument = instrument
        monthly = load_native_period_candles(self.monthly_path, Timeframe.MONTHLY)
        weekly = load_native_period_candles(self.weekly_path, Timeframe.WEEKLY)
        self._events: dict[Timeframe, list[_PublishedLevel]] = {
            Timeframe.MONTHLY: [
                _PublishedLevel(
                    period_end(Timeframe.MONTHLY, candle.open_time),
                    compute_levels(as_candle(candle), Timeframe.MONTHLY, instrument),
                )
                for candle in monthly
            ],
            Timeframe.WEEKLY: [
                _PublishedLevel(
                    period_end(Timeframe.WEEKLY, candle.open_time),
                    compute_levels(as_candle(candle), Timeframe.WEEKLY, instrument),
                )
                for candle in weekly
            ],
        }
        self._index = {Timeframe.MONTHLY: 0, Timeframe.WEEKLY: 0}
        self._published: dict[Timeframe, LevelSet | None] = {
            Timeframe.MONTHLY: None,
            Timeframe.WEEKLY: None,
        }
        self._last_advance: datetime | None = None
        self.execution_candles_ignored = 0
        self.published_count = {"MONTHLY": 0, "WEEKLY": 0}
        self.metadata = {
            "source_mode": "native_timeframe_files",
            "timestamp_timezone": "UTC",
            "level_price_side": "BID",
            "publication_rule": "period_end <= replay_time",
            "monthly": self._source_metadata(self.monthly_path, monthly, Timeframe.MONTHLY),
            "weekly": self._source_metadata(self.weekly_path, weekly, Timeframe.WEEKLY),
        }

    @staticmethod
    def _source_metadata(
        path: Path,
        candles: list[BidAskCandle],
        timeframe: Timeframe,
    ) -> dict[str, object]:
        return {
            "timeframe": timeframe.value,
            "path": str(path),
            "sha256": _sha256(path),
            "bars": len(candles),
            "first_period": candles[0].open_time.isoformat(sep=" "),
            "last_period": candles[-1].open_time.isoformat(sep=" "),
            "first_available_at": period_end(timeframe, candles[0].open_time).isoformat(sep=" "),
            "last_available_at": period_end(timeframe, candles[-1].open_time).isoformat(sep=" "),
        }

    def advance_to(self, when: datetime) -> None:
        """Publish only candles whose complete period ended by ``when``."""
        moment = _normalize_utc(when)
        if self._last_advance is not None and moment < self._last_advance:
            raise PeriodSourceError(
                f"period level feed clock moved backwards: {moment} < {self._last_advance}"
            )
        self._last_advance = moment
        for timeframe in (Timeframe.MONTHLY, Timeframe.WEEKLY):
            events = self._events[timeframe]
            index = self._index[timeframe]
            while index < len(events) and events[index].available_at <= moment:
                self._published[timeframe] = events[index].level_set
                index += 1
                self.published_count[timeframe.value] += 1
            self._index[timeframe] = index

    def add(self, _execution_candle: object) -> None:
        """Accept the replay protocol while deliberately ignoring M15 candles.

        The execution candle must never mutate Monthly/Weekly reference levels.
        This method exists only so the replay's Phase C path can remain uniform.
        """
        self.execution_candles_ignored += 1

    def level_sets(self) -> tuple[LevelSet | None, LevelSet | None]:
        return self._published[Timeframe.MONTHLY], self._published[Timeframe.WEEKLY]

    @property
    def monthly(self) -> LevelSet | None:
        return self._published[Timeframe.MONTHLY]

    @property
    def weekly(self) -> LevelSet | None:
        return self._published[Timeframe.WEEKLY]

    def to_dict(self) -> dict[str, object]:
        return {
            "metadata": self.metadata,
            "published": dict(self.published_count),
            "execution_candles_used_for_levels": 0,
            "execution_candles_ignored": self.execution_candles_ignored,
            "active_monthly_period": self.monthly.period if self.monthly else None,
            "active_weekly_period": self.weekly.period if self.weekly else None,
        }


def native_levels_as_of(
    monthly_path: str | Path,
    weekly_path: str | Path,
    instrument: str,
    as_of: datetime,
) -> tuple[LevelSet | None, LevelSet | None]:
    """Convenience selector for CLI inspection, using the same causal feed."""
    # Keep the convenience selector aligned with the modular production path:
    # native candles are published by the data feed, then consumed by the line
    # generator. The legacy combined adapter is not used here.
    from .systems.levels import NumericLineGenerationSystem

    feed = NativePeriodCandleFeed(monthly_path, weekly_path, instrument)
    line_system = NumericLineGenerationSystem(
        instrument, source_metadata=feed.metadata
    )
    line_system.consume(feed.advance_to(as_of))
    return line_system.level_sets()
