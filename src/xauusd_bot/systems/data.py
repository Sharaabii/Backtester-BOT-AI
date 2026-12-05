"""Candle data system for execution and native Monthly/Weekly candle feeds.

The data system owns file/provider access and temporal publication. It emits
execution candle events and completed native-period candle events. It does
not calculate strategy levels or decide whether a line is tradeable.
"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Iterator

from ..period_sources import CompletedPeriodCandle, NativePeriodCandleFeed
from ..streaming import BarOpenEvent, CompletedCandleEvent, CsvReplayFeed, ReplayFeed


class CandleDataSystem:
    """Boundary around chronological execution and native-period candle data."""

    def __init__(
        self,
        source: ReplayFeed,
        native_period_source: NativePeriodCandleFeed | None = None,
    ) -> None:
        if not callable(getattr(source, "events", None)):
            raise TypeError("execution candle source must implement ReplayFeed.events()")
        self.source = source
        self.native_period_source = native_period_source

    @classmethod
    def from_csv(
        cls,
        path: str | Path,
        *,
        instrument: str = "XAUUSD",
        monthly_path: str | Path | None = None,
        weekly_path: str | Path | None = None,
    ) -> "CandleDataSystem":
        if (monthly_path is None) != (weekly_path is None):
            raise ValueError("both native Monthly and Weekly candle paths must be configured")
        native_source = (
            NativePeriodCandleFeed(monthly_path, weekly_path, instrument)
            if monthly_path is not None and weekly_path is not None
            else None
        )
        return cls(
            CsvReplayFeed(path, instrument=instrument),
            native_period_source=native_source,
        )

    def events(self) -> Iterator[BarOpenEvent | CompletedCandleEvent]:
        """Yield the execution feed's chronological open/completed events."""
        yield from self.source.events()

    def advance_native_periods(self, when: datetime) -> tuple[CompletedPeriodCandle, ...]:
        """Publish closed Monthly/Weekly candles available by ``when``."""
        if self.native_period_source is None:
            return ()
        return self.native_period_source.advance_to(when)

    @property
    def native_period_metadata(self) -> dict[str, object] | None:
        return self.native_period_source.metadata if self.native_period_source else None

    @property
    def path(self) -> Path | None:
        value = getattr(self.source, "path", None)
        return Path(value) if value is not None else None

    @property
    def total_bars(self) -> int | None:
        value = getattr(self.source, "total_bars", None)
        return int(value) if value is not None else None

    @property
    def source_feed(self) -> ReplayFeed:
        """Expose the protocol object for explicit compatibility/injection."""
        return self.source

    def to_dict(self) -> dict[str, object]:
        return {
            "system": "candle_data",
            "mode": "single_pass_replay",
            "path": str(self.path) if self.path is not None else None,
            "timeframe": "execution_feed",
            "total_bars": self.total_bars,
            "bar_open_and_completed_events": True,
            "native_period_sources": self.native_period_metadata,
            "native_periods_published": (
                self.native_period_source.to_dict().get("published", {})
                if self.native_period_source is not None
                else {}
            ),
        }
