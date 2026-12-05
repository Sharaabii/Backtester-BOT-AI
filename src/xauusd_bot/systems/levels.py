"""Numeric line-generation system, independent from data loading and charts."""

from __future__ import annotations

from datetime import datetime
from typing import Mapping, Sequence

from ..levels import LevelSet, compute_levels
from ..market_data import Candle, Timeframe, as_candle
from ..period_sources import CompletedPeriodCandle
from .contracts import LineBook, NumericLineSnapshot


class NumericLineGenerationSystem:
    """Consume completed native candles and publish numeric Monthly/Weekly lines.

    This system receives candle events from ``CandleDataSystem``. It does not
    open CSV files, inspect execution M15 candles, render charts, or consume
    images. The existing ``compute_levels`` formula remains authoritative.
    """

    def __init__(
        self,
        instrument: str = "XAUUSD",
        *,
        source_metadata: Mapping[str, object] | None = None,
    ) -> None:
        self.instrument = instrument
        self._source_metadata = dict(source_metadata or {})
        self._monthly: NumericLineSnapshot | None = None
        self._weekly: NumericLineSnapshot | None = None
        self._monthly_levels: LevelSet | None = None
        self._weekly_levels: LevelSet | None = None
        self._published_count = {"MONTHLY": 0, "WEEKLY": 0}
        self._execution_candles_ignored = 0
        self._book = LineBook(None, None, None, None)

    @property
    def metadata(self) -> dict[str, object]:
        return {
            "source_mode": "native_timeframe_candle_events",
            "timestamp_timezone": "UTC",
            **self._source_metadata,
        }

    @property
    def monthly(self) -> LevelSet | None:
        return self._monthly_levels

    @property
    def weekly(self) -> LevelSet | None:
        return self._weekly_levels

    def consume(self, events: Sequence[CompletedPeriodCandle]) -> None:
        """Build and publish levels from already completed native candle events."""
        for event in events:
            if event.timeframe not in (Timeframe.MONTHLY, Timeframe.WEEKLY):
                raise ValueError(
                    f"unsupported timeframe for dynamic lines: {event.timeframe.value}"
                )
            levels = compute_levels(
                as_candle(event.candle), event.timeframe, self.instrument
            )
            snapshot = NumericLineSnapshot.from_level_set(
                levels,
                available_at=event.available_at,
                source_sha256=event.source_sha256,
            )
            if event.timeframe is Timeframe.MONTHLY:
                self._monthly_levels = levels
                self._monthly = snapshot
            else:
                self._weekly_levels = levels
                self._weekly = snapshot
            self._published_count[event.timeframe.value] += 1
        self._refresh_book()

    def add(self, execution_candle: Candle | object) -> None:
        """Keep the replay protocol uniform while ignoring execution candles."""
        self._execution_candles_ignored += 1

    def advance_to(self, when: datetime) -> None:
        """Legacy API guard: native lines must be supplied as candle events."""
        raise RuntimeError(
            "NumericLineGenerationSystem does not read or advance data sources; "
            "call CandleDataSystem.advance_native_periods() and consume its events"
        )

    def _refresh_book(self) -> None:
        self._book = LineBook(
            monthly=self._monthly,
            weekly=self._weekly,
            monthly_levels=self._monthly_levels,
            weekly_levels=self._weekly_levels,
        )

    def line_book(self) -> LineBook:
        """Return the latest immutable numeric line book for the trader."""
        return self._book

    def level_sets(self):
        """Compatibility method returning the numeric engine's LevelSets."""
        return self._book.require_numeric_levels()

    def to_dict(self) -> dict[str, object]:
        return {
            "system": "numeric_line_generation",
            "source": self.metadata,
            "published": dict(self._published_count),
            "execution_candles_used_for_levels": 0,
            "execution_candles_ignored": self._execution_candles_ignored,
            "current_numeric_line_snapshots": self._book.to_dict(),
            "chart_rendering": "not_enabled",
            "images_emitted": False,
        }


class LegacyAggregationLevelSystem:
    """Explicit compatibility adapter for legacy in-memory test/library feeds.

    This class is never selected by the shipped project configuration. It has
    no numeric source-file snapshots because its caller explicitly opted into
    the old M15 aggregation path.
    """

    def __init__(self, source) -> None:
        self.source = source

    @property
    def metadata(self) -> dict[str, object]:
        return {
            "source_mode": "explicit_legacy_in_memory_aggregation",
            "execution_candles_used_for_levels": self.source.completed_bars,
        }

    @property
    def monthly(self):
        return self.source.monthly

    @property
    def weekly(self):
        return self.source.weekly

    def advance_to(self, when: datetime) -> None:
        self.source.advance_to(when)

    def consume(self, events: Sequence[CompletedPeriodCandle]) -> None:
        if events:
            raise RuntimeError("legacy aggregation mode cannot consume native period candles")

    def add(self, execution_candle: Candle | object) -> None:
        self.source.add(execution_candle)

    def level_sets(self):
        return self.source.level_sets()

    def line_book(self) -> LineBook:
        monthly, weekly = self.source.level_sets()
        return LineBook(None, None, monthly, weekly)

    def to_dict(self) -> dict[str, object]:
        return {
            "system": "legacy_aggregation_compatibility",
            "source": self.source.to_dict(),
            "chart_rendering": "not_enabled",
            "images_emitted": False,
        }
