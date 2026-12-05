"""Deterministic dynamic levels: nine equal divisions of one closed candle.

Level[i] = Low + i * (High - Low) / 8, i = 0..8.
Level 0 is the low, level 4 the midpoint, level 8 the high. No other
calculations exist in this module.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Sequence

from .market_data import (
    Candle,
    Timeframe,
    last_closed_candle,
    period_label,
)

LEVEL_COUNT = 9


@dataclass(frozen=True)
class Level:
    instrument: str
    timeframe: Timeframe
    period: str
    index: int
    price: float

    @property
    def level_id(self) -> str:
        """Stable identifier: instrument:timeframe:period:Lindex."""
        return f"{self.instrument}:{self.timeframe.value}:{self.period}:L{self.index}"

    def to_dict(self) -> dict[str, object]:
        return {
            "id": self.level_id,
            "instrument": self.instrument,
            "timeframe": self.timeframe.value,
            "period": self.period,
            "index": self.index,
            "price": self.price,
        }


@dataclass(frozen=True)
class LevelSet:
    instrument: str
    timeframe: Timeframe
    candle: Candle
    levels: tuple[Level, ...]

    @property
    def period(self) -> str:
        return period_label(self.timeframe, self.candle.open_time)

    @property
    def step(self) -> float:
        return (self.candle.high - self.candle.low) / (LEVEL_COUNT - 1)

    def to_dict(self) -> dict[str, object]:
        return {
            "instrument": self.instrument,
            "timeframe": self.timeframe.value,
            "period": self.period,
            "candle": self.candle.to_dict(),
            "levels": [level.to_dict() for level in self.levels],
        }


def compute_levels(
    candle: Candle, timeframe: Timeframe, instrument: str
) -> LevelSet:
    """Build the nine levels of a single *closed* candle."""
    if timeframe not in (Timeframe.MONTHLY, Timeframe.WEEKLY):
        raise ValueError("levels are only defined for MONTHLY and WEEKLY candles")

    step = (candle.high - candle.low) / (LEVEL_COUNT - 1)
    period = period_label(timeframe, candle.open_time)
    levels = tuple(
        Level(
            instrument=instrument,
            timeframe=timeframe,
            period=period,
            index=index,
            price=candle.high if index == LEVEL_COUNT - 1 else candle.low + index * step,
        )
        for index in range(LEVEL_COUNT)
    )
    return LevelSet(
        instrument=instrument,
        timeframe=timeframe,
        candle=candle,
        levels=levels,
    )


def last_closed_levels(
    candles: Sequence[Candle],
    timeframe: Timeframe,
    instrument: str,
    as_of: datetime,
) -> LevelSet | None:
    """Levels from the last *fully closed* candle at ``as_of``, else ``None``."""
    candle = last_closed_candle(candles, timeframe, as_of)
    if candle is None:
        return None
    return compute_levels(candle, timeframe, instrument)
