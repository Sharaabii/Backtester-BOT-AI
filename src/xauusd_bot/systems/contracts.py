"""Immutable contracts shared by the independent application systems.

Line contracts intentionally contain numeric values and source metadata only.
They do not contain chart images, rendered geometry, pixels, or UI state.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from ..levels import LevelSet
from ..market_data import Timeframe


@dataclass(frozen=True)
class NumericLine:
    """One tradeable line represented by its numeric price and stable identity."""

    line_id: str
    instrument: str
    timeframe: str
    period: str
    index: int
    price: float

    def to_dict(self) -> dict[str, object]:
        return {
            "line_id": self.line_id,
            "instrument": self.instrument,
            "timeframe": self.timeframe,
            "period": self.period,
            "index": self.index,
            "price": self.price,
        }


@dataclass(frozen=True)
class NumericLineSnapshot:
    """A deterministic, non-visual publication of one closed period's lines."""

    snapshot_id: str
    instrument: str
    timeframe: str
    period: str
    source_open_time: datetime
    available_at: datetime
    source_sha256: str
    source_open: float
    source_high: float
    source_low: float
    source_close: float
    step: float
    lines: tuple[NumericLine, ...]

    @classmethod
    def from_level_set(
        cls,
        level_set: LevelSet,
        *,
        available_at: datetime,
        source_sha256: str,
    ) -> "NumericLineSnapshot":
        candle = level_set.candle
        lines = tuple(
            NumericLine(
                line_id=level.level_id,
                instrument=level.instrument,
                timeframe=level.timeframe.value,
                period=level.period,
                index=level.index,
                price=float(level.price),
            )
            for level in level_set.levels
        )
        identity = {
            "instrument": level_set.instrument,
            "timeframe": level_set.timeframe.value,
            "period": level_set.period,
            "source_open_time": candle.open_time.isoformat(sep=" "),
            "source_sha256": source_sha256,
            "lines": [line.to_dict() for line in lines],
        }
        digest = hashlib.sha256(
            json.dumps(identity, sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest()
        return cls(
            snapshot_id=f"{level_set.instrument}:{level_set.timeframe.value}:{level_set.period}:{digest[:16]}",
            instrument=level_set.instrument,
            timeframe=level_set.timeframe.value,
            period=level_set.period,
            source_open_time=candle.open_time,
            available_at=available_at,
            source_sha256=source_sha256,
            source_open=float(candle.open),
            source_high=float(candle.high),
            source_low=float(candle.low),
            source_close=float(candle.close),
            step=float(level_set.step),
            lines=lines,
        )

    def to_dict(self) -> dict[str, object]:
        """Serialize only numeric/source facts; never a chart or image."""
        return {
            "snapshot_id": self.snapshot_id,
            "instrument": self.instrument,
            "timeframe": self.timeframe,
            "period": self.period,
            "source_open_time": self.source_open_time.isoformat(sep=" "),
            "available_at": self.available_at.isoformat(sep=" "),
            "source_sha256": self.source_sha256,
            "source_ohlc": {
                "open": self.source_open,
                "high": self.source_high,
                "low": self.source_low,
                "close": self.source_close,
            },
            "step": self.step,
            "lines": [line.to_dict() for line in self.lines],
        }


@dataclass(frozen=True)
class LineBook:
    """The latest published Monthly and Weekly numeric snapshots."""

    monthly: NumericLineSnapshot | None
    weekly: NumericLineSnapshot | None
    monthly_levels: LevelSet | None
    weekly_levels: LevelSet | None

    def snapshot_ids(self) -> dict[str, str | None]:
        return {
            "monthly": self.monthly.snapshot_id if self.monthly else None,
            "weekly": self.weekly.snapshot_id if self.weekly else None,
        }

    def to_dict(self) -> dict[str, object]:
        return {
            "monthly": self.monthly.to_dict() if self.monthly else None,
            "weekly": self.weekly.to_dict() if self.weekly else None,
        }

    def require_numeric_levels(self) -> tuple[LevelSet | None, LevelSet | None]:
        """Return the numeric LevelSet values consumed by the strategy engine."""
        return self.monthly_levels, self.weekly_levels
