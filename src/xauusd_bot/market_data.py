"""Market data: candles, aggregation to Monthly/Weekly, and data providers.

All timestamps are naive UTC. A Monthly candle for 2026-10 is considered closed
once 2026-11-01 00:00 has been reached; a Weekly candle is closed once the next
Monday 00:00 has been reached. Forming candles are therefore never used.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum
from pathlib import Path
from typing import Iterable, Protocol, Sequence


class MarketDataError(ValueError):
    """Raised when market data cannot be read or is internally inconsistent."""


class Timeframe(StrEnum):
    M5 = "M5"
    M15 = "M15"
    H1 = "H1"
    WEEKLY = "WEEKLY"
    MONTHLY = "MONTHLY"


@dataclass(frozen=True, order=True)
class Candle:
    """An OHLCV candle. ``open_time`` is the candle's period open in UTC."""

    open_time: datetime
    open: float
    high: float
    low: float
    close: float
    volume: float = 0.0

    def __post_init__(self) -> None:
        if self.high < self.low:
            raise MarketDataError(
                f"candle at {self.open_time} has high {self.high} below low {self.low}"
            )

    def to_dict(self) -> dict[str, object]:
        return {
            "open_time": self.open_time.isoformat(sep=" "),
            "open": self.open,
            "high": self.high,
            "low": self.low,
            "close": self.close,
            "volume": self.volume,
        }


# ---------------------------------------------------------------------------
# Period arithmetic
# ---------------------------------------------------------------------------

def period_start(timeframe: Timeframe, when: datetime) -> datetime:
    """Return the start of the period containing ``when``."""
    if timeframe is Timeframe.MONTHLY:
        return datetime(when.year, when.month, 1)
    if timeframe is Timeframe.WEEKLY:
        monday = when - timedelta(days=when.weekday())
        return datetime(monday.year, monday.month, monday.day)
    raise ValueError(f"{timeframe} has no calendar period")


def period_end(timeframe: Timeframe, period_open: datetime) -> datetime:
    """Return the exclusive end (first instant of the next period)."""
    if timeframe is Timeframe.MONTHLY:
        if period_open.month == 12:
            return datetime(period_open.year + 1, 1, 1)
        return datetime(period_open.year, period_open.month + 1, 1)
    if timeframe is Timeframe.WEEKLY:
        start = period_start(Timeframe.WEEKLY, period_open)
        return start + timedelta(days=7)
    raise ValueError(f"{timeframe} has no calendar period")


def period_label(timeframe: Timeframe, period_open: datetime) -> str:
    """Stable human-readable period id, e.g. ``2026-10`` or ``2026-W43``."""
    if timeframe is Timeframe.MONTHLY:
        return period_open.strftime("%Y-%m")
    if timeframe is Timeframe.WEEKLY:
        iso = period_start(Timeframe.WEEKLY, period_open).isocalendar()
        return f"{iso.year}-W{iso.week:02d}"
    return period_open.strftime("%Y-%m-%d %H:%M")


# ---------------------------------------------------------------------------
# Aggregation and completed-candle selection
# ---------------------------------------------------------------------------

def aggregate(candles: Iterable[Candle], timeframe: Timeframe) -> list[Candle]:
    """Aggregate lower-timeframe candles into ``timeframe`` candles.

    Candles are grouped by calendar period (Monday-based ISO weeks, calendar
    months). Volume is summed; gaps are preserved as-is.
    """
    if timeframe not in (Timeframe.WEEKLY, Timeframe.MONTHLY):
        raise ValueError(f"cannot aggregate into {timeframe}")

    ordered = sorted(candles, key=lambda c: c.open_time)
    buckets: dict[datetime, list[Candle]] = {}
    for candle in ordered:
        buckets.setdefault(period_start(timeframe, candle.open_time), []).append(candle)

    result: list[Candle] = []
    for start in sorted(buckets):
        group = buckets[start]
        result.append(
            Candle(
                open_time=group[0].open_time,
                open=group[0].open,
                high=max(c.high for c in group),
                low=min(c.low for c in group),
                close=group[-1].close,
                volume=sum(c.volume for c in group),
            )
        )
    return result


def completed_periods(
    candles: Sequence[Candle], timeframe: Timeframe
) -> list[tuple[datetime, Candle]]:
    """Pair each aggregated candle with its exclusive period end (sorted)."""
    pairs = [(period_end(timeframe, c.open_time), c) for c in candles]
    pairs.sort(key=lambda pair: pair[0])
    return pairs


def last_closed_candle(
    candles: Sequence[Candle], timeframe: Timeframe, as_of: datetime
) -> Candle | None:
    """Return the most recent candle whose period has fully closed at ``as_of``."""
    best: Candle | None = None
    for candle in candles:
        if period_end(timeframe, candle.open_time) <= as_of:
            if best is None or candle.open_time > best.open_time:
                best = candle
    return best


# ---------------------------------------------------------------------------
# Providers
# ---------------------------------------------------------------------------

class MarketDataProvider(Protocol):
    """Read-only candle source. Implementations must never fill a forming candle."""

    def candles(self) -> list[Candle]: ...


@dataclass(frozen=True)
class MemoryProvider:
    """In-memory candle feed used by tests and paper replay."""

    data: tuple[Candle, ...]

    def __init__(self, data: Iterable[Candle]) -> None:
        object.__setattr__(self, "data", tuple(sorted(data, key=lambda c: c.open_time)))

    def candles(self) -> list[Candle]:
        return list(self.data)


_TIME_FORMATS = (
    "%Y.%m.%d %H:%M:%S",
    "%Y.%m.%d %H:%M",
    "%Y-%m-%d %H:%M:%S",
    "%Y-%m-%d %H:%M",
    "%Y-%m-%dT%H:%M:%S",
    "%Y-%m-%dT%H:%M",
)


def parse_time(text: str) -> datetime:
    text = text.strip()
    for fmt in _TIME_FORMATS:
        try:
            return datetime.strptime(text, fmt)
        except ValueError:
            continue
    raise MarketDataError(f"unrecognised timestamp: {text!r}")


class CsvProvider:
    """CSV feed with header ``time,open,high,low,close[,volume]``."""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)

    def candles(self) -> list[Candle]:
        if not self.path.exists():
            raise MarketDataError(f"CSV file not found: {self.path}")

        out: list[Candle] = []
        with self.path.open("r", encoding="utf-8", newline="") as handle:
            for line_number, raw in enumerate(handle, start=1):
                line = raw.strip()
                if not line:
                    continue
                fields = [part.strip() for part in line.split(",")]
                if line_number == 1 and not fields[0][:4].isdigit():
                    continue  # header
                if len(fields) < 5:
                    raise MarketDataError(
                        f"{self.path}:{line_number}: expected at least 5 columns"
                    )
                try:
                    out.append(
                        Candle(
                            open_time=parse_time(fields[0]),
                            open=float(fields[1]),
                            high=float(fields[2]),
                            low=float(fields[3]),
                            close=float(fields[4]),
                            volume=float(fields[5]) if len(fields) > 5 and fields[5] else 0.0,
                        )
                    )
                except (ValueError, MarketDataError) as exc:
                    raise MarketDataError(
                        f"{self.path}:{line_number}: invalid candle ({exc})"
                    ) from exc

        out.sort(key=lambda c: c.open_time)
        return out


class MT5Provider:
    """Read-only MetaTrader 5 feed.

    The optional ``MetaTrader5`` package is imported lazily; it is not required
    for backtesting or paper simulation.
    """

    def __init__(
        self,
        symbol: str,
        timeframe: Timeframe = Timeframe.H1,
        count: int = 50_000,
        terminal_path: str | None = None,
    ) -> None:
        self.symbol = symbol
        self.timeframe = timeframe
        self.count = count
        self.terminal_path = terminal_path

    def _mt5(self):
        try:
            import MetaTrader5 as mt5  # type: ignore[import-not-found]
        except ModuleNotFoundError as exc:  # pragma: no cover - environment dependent
            raise MarketDataError(
                "MetaTrader5 package is not installed; install it in this project's "
                "virtual environment before using the live feed."
            ) from exc
        return mt5

    def candles(self) -> list[Candle]:  # pragma: no cover - requires live terminal
        mt5 = self._mt5()
        tf_name = f"TIMEFRAME_{self.timeframe.value}"
        tf = getattr(mt5, tf_name, None)
        if tf is None:
            raise MarketDataError(f"MT5 does not expose {tf_name}")
        if self.terminal_path:
            if not mt5.initialize(self.terminal_path):
                raise MarketDataError(f"MT5 initialize failed: {mt5.last_error()}")
        if not mt5.symbol_select(self.symbol, True):
            raise MarketDataError(f"MT5 could not select symbol {self.symbol}")
        rates = mt5.copy_rates_from_pos(self.symbol, tf, 0, self.count)
        if rates is None:
            raise MarketDataError(f"MT5 returned no rates: {mt5.last_error()}")
        return [
            Candle(
                open_time=datetime.fromtimestamp(int(row["time"])),
                open=float(row["open"]),
                high=float(row["high"]),
                low=float(row["low"]),
                close=float(row["close"]),
                volume=float(row["tick_volume"]),
            )
            for row in rates
        ]


# ---------------------------------------------------------------------------
# Bid/Ask historical candles with a recorded closing spread.
# ---------------------------------------------------------------------------

@dataclass(frozen=True, order=True)
class BidAskCandle:
    """A full Bid/Ask OHLCV candle plus a recorded closing spread.

    ``open_time`` is the candle open in UTC. Timezone-aware timestamps (for
    example ``2005-01-02 21:00:00+00:00``) are normalised to naive UTC so the
    rest of the engine keeps operating on naive datetimes.

    The :attr:`open`/`high`/`low`/`close`/`volume` *properties* expose the BID
    side, so a ``BidAskCandle`` can be passed anywhere a ``Candle`` is expected
    (level aggregation, cycle evaluation, equity). The real ask fields are used
    by the broker for execution.
    """

    open_time: datetime
    bid_open: float
    bid_high: float
    bid_low: float
    bid_close: float
    ask_open: float
    ask_high: float
    ask_low: float
    ask_close: float
    ask_volume: float = 0.0
    bid_volume: float = 0.0
    spread_close: float = 0.0

    def __post_init__(self) -> None:
        if self.bid_high < self.bid_low:
            raise MarketDataError(f"bid OHLC inconsistent at {self.open_time}")
        if self.ask_high < self.ask_low:
            raise MarketDataError(f"ask OHLC inconsistent at {self.open_time}")
        if self.bid_open > self.ask_open + 1e-9:
            raise MarketDataError(f"bid_open > ask_open at {self.open_time}")
        if self.bid_high > self.ask_high + 1e-9:
            raise MarketDataError(f"bid_high > ask_high at {self.open_time}")
        if self.bid_low > self.ask_low + 1e-9:
            raise MarketDataError(f"bid_low > ask_low at {self.open_time}")
        if self.bid_close > self.ask_close + 1e-9:
            raise MarketDataError(f"bid_close > ask_close at {self.open_time}")
        if self.bid_volume < 0 or self.ask_volume < 0:
            raise MarketDataError(f"negative volume at {self.open_time}")
        if self.spread_close < -1e-9:
            raise MarketDataError(f"negative spread_close at {self.open_time}")
        if abs(self.spread_close - (self.ask_close - self.bid_close)) > 1e-6:
            raise MarketDataError(
                f"spread_close {self.spread_close} != ask_close-bid_close "
                f"{(self.ask_close - self.bid_close):.6f} at {self.open_time}"
            )

    @property
    def open(self) -> float:
        return self.bid_open

    @property
    def high(self) -> float:
        return self.bid_high

    @property
    def low(self) -> float:
        return self.bid_low

    @property
    def close(self) -> float:
        return self.bid_close

    @property
    def volume(self) -> float:
        return self.bid_volume

    def to_dict(self) -> dict[str, object]:
        return {
            "open_time": self.open_time.isoformat(sep=" "),
            "bid_open": self.bid_open,
            "bid_high": self.bid_high,
            "bid_low": self.bid_low,
            "bid_close": self.bid_close,
            "bid_volume": self.bid_volume,
            "ask_open": self.ask_open,
            "ask_high": self.ask_high,
            "ask_low": self.ask_low,
            "ask_close": self.ask_close,
            "ask_volume": self.ask_volume,
            "spread_close": self.spread_close,
        }

    @classmethod
    def from_dict(cls, payload: dict[str, object]) -> "BidAskCandle":
        return cls(
            open_time=parse_time(str(payload["open_time"])),
            bid_open=float(payload["bid_open"]),
            bid_high=float(payload["bid_high"]),
            bid_low=float(payload["bid_low"]),
            bid_close=float(payload["bid_close"]),
            bid_volume=float(payload.get("bid_volume", 0.0)),
            ask_open=float(payload["ask_open"]),
            ask_high=float(payload["ask_high"]),
            ask_low=float(payload["ask_low"]),
            ask_close=float(payload["ask_close"]),
            ask_volume=float(payload.get("ask_volume", 0.0)),
            spread_close=float(payload.get("spread_close", 0.0)),
        )


def as_candle(ba: BidAskCandle) -> Candle:
    """Downsample a BidAskCandle to a single-price Candle on the BID side."""
    return Candle(
        open_time=ba.open_time,
        open=ba.bid_open,
        high=ba.bid_high,
        low=ba.bid_low,
        close=ba.bid_close,
        volume=ba.bid_volume,
    )


class CsvBidAskProvider:
    """Reader for the 12-column Bid/Ask CSV feed.

    Header: ``timestamp,bid_open,bid_high,bid_low,bid_close,bid_volume,
    ask_open,ask_high,ask_low,ask_close,ask_volume,spread_close``.
    Timestamps may be timezone-aware (e.g. ``+00:00``); they are normalised to
    naive UTC so the rest of the engine keeps operating on naive datetimes.
    """

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)

    def candles(self) -> list[BidAskCandle]:
        if not self.path.exists():
            raise MarketDataError(f"CSV file not found: {self.path}")
        out: list[BidAskCandle] = []
        with self.path.open("r", encoding="utf-8", newline="") as handle:
            for line_number, raw in enumerate(handle, start=1):
                line = raw.strip()
                if not line:
                    continue
                fields = [part.strip() for part in line.split(",")]
                if line_number == 1:
                    if fields[0] != "timestamp" or len(fields) != 12:
                        raise MarketDataError(
                            f"{self.path}:{line_number}: expected the 12-column "
                            "Bid/Ask header"
                        )
                    continue
                if len(fields) != 12:
                    raise MarketDataError(
                        f"{self.path}:{line_number}: expected 12 columns, "
                        f"got {len(fields)}"
                    )
                try:
                    t = datetime.fromisoformat(fields[0])
                    if t.tzinfo is not None:
                        t = t.replace(tzinfo=None) - t.tzinfo.utcoffset(t)
                    out.append(
                        BidAskCandle(
                            open_time=t,
                            bid_open=float(fields[1]),
                            bid_high=float(fields[2]),
                            bid_low=float(fields[3]),
                            bid_close=float(fields[4]),
                            bid_volume=float(fields[5]) if fields[5] else 0.0,
                            ask_open=float(fields[6]),
                            ask_high=float(fields[7]),
                            ask_low=float(fields[8]),
                            ask_close=float(fields[9]),
                            ask_volume=float(fields[10]) if fields[10] else 0.0,
                            spread_close=float(fields[11]),
                        )
                    )
                except (ValueError, MarketDataError) as exc:
                    raise MarketDataError(
                        f"{self.path}:{line_number}: invalid candle ({exc})"
                    ) from exc
        out.sort(key=lambda c: c.open_time)
        return out


def candles_from_path(path: str | Path) -> list[Candle | BidAskCandle]:
    """Choose the CSV reader from the header row."""
    path = Path(path)
    if not path.exists():
        raise MarketDataError(f"CSV file not found: {path}")
    with path.open("r", encoding="utf-8", newline="") as handle:
        first = handle.readline().strip()
    if first.startswith("timestamp,"):
        return CsvBidAskProvider(path).candles()
    return CsvProvider(path).candles()
