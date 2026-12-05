"""Strict single-pass M15 execution replay feed and legacy aggregation helpers.

The historical CSV physically contains future rows.  The replay must never read
one before it is due, and must never be able to hand a future candle to the
strategy.  This module provides the only data path the backtest engine uses:

* :class:`CsvReplayFeed` reads the file row by row in two parsing stages.  The
  **open stage** converts only the timestamp and the two opening quotes and
  yields a :class:`BarOpenEvent`; the row's High/Low/Close text stays unparsed.
  Only when the replay has finished that bar and asks for the next event does
  the **close stage** convert the remaining fields, build the candle, validate
  its shape and yield :class:`CompletedCandleEvent`.  The next row is read only
  after that.
* :class:`IncrementalPeriodAggregator` folds each *completed* M15 candle into the
  active Monthly and Weekly buckets and publishes a nine-level ``LevelSet`` only
  when the period has provably ended (``period_end <= simulated_time``).  The
  forming bucket is private and never exposed.

There is deliberately no ``candles()`` accessor, no indexing and no
``peek``/``next`` look-ahead on either feed.
"""

from __future__ import annotations

import csv
import math
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Iterator, Protocol, Sequence

from .levels import LevelSet, compute_levels
from .session_calendar import SessionCalendar, leading_period_gap
from .market_data import (
    BidAskCandle,
    Candle,
    MarketDataError,
    Timeframe,
    parse_time,
    period_end,
    period_start,
)

#: The historical feed is an M15 series; a bar covers ``[T, T + 15 minutes)``.
BAR_INTERVAL = timedelta(minutes=15)

#: Recorded spread must equal ``ask_close - bid_close`` to this precision.  The
#: shipped CSV carries three decimals and satisfies this exactly; the tolerance
#: only absorbs float parsing, never a real spread disagreement.
SPREAD_TOLERANCE = 1e-6

_BID_ASK_HEADER = "timestamp,"


def _number(text: str) -> float:
    """Convert one CSV field to a float.

    The single numeric-parsing seam of the feed, so a test can prove *when* a
    field is converted: the open stage must never convert a High, Low or Close.
    """
    return float(text)


class ReplayDataError(MarketDataError):
    """The historical feed is malformed; replay must not silently repair it."""


# ---------------------------------------------------------------------------
# Events: the only two things the replay is allowed to see
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class BarOpenEvent:
    """What is known at time ``T``: the timestamp and the opening quotes.

    Deliberately carries no High, Low or Close, no future timestamp and no
    reference to any candle object, so a strategy decision taken at ``T`` cannot
    reach the interval's outcome.  ``ask_open`` is empty (equal to the bid) for
    single-price series, where the broker reconstructs the ask from the spread.
    """

    open_time: datetime
    bid_open: float
    ask_open: float
    instrument: str
    is_bid_ask: bool
    row_number: int = 0

    @property
    def open_price(self) -> float:
        """The single reference price a strategy may use: the series bid open."""
        return self.bid_open


@dataclass(frozen=True)
class CompletedCandleEvent:
    """The completed candle of ``[open_time, close_time)``.

    Only produced after the interval has ended and the bar-open decision for
    that same interval has already been taken.
    """

    open_time: datetime
    close_time: datetime
    candle: Candle | BidAskCandle
    row_number: int = 0


ReplayEvent = BarOpenEvent | CompletedCandleEvent


@dataclass(frozen=True)
class _BarOpen:
    """What the open stage of the parser knows about one row.

    The row's raw fields stay in the CSV reader's own ``fields`` list; nothing
    else from the row has been converted yet, and no candle exists.
    """

    open_time: datetime
    bid_open: float
    ask_open: float
    is_bid_ask: bool


class ReplayFeed(Protocol):
    """Single-pass event source.  No random access, no full-history accessor."""

    def events(self) -> Iterator[ReplayEvent]: ...


# ---------------------------------------------------------------------------
# Validation helpers
# ---------------------------------------------------------------------------


def _check_finite(value: float, name: str, row_number: int, stamp: str) -> None:
    if not math.isfinite(value):
        raise ReplayDataError(
            f"row {row_number} ({stamp}): {name} is not a finite number ({value!r})"
        )


def validate_bar_open(
    open_time: datetime,
    *,
    row_number: int = 0,
    previous: datetime | None = None,
    require_grid: bool = False,
    interval: timedelta = BAR_INTERVAL,
) -> None:
    """Check everything that is knowable at ``T``: the timestamp itself.

    This is the *open stage* contract, so a malformed or misordered timestamp
    fails before any intrabar price has been converted.
    """
    stamp = open_time.isoformat(sep=" ")
    where = f"row {row_number} ({stamp})"

    if previous is not None:
        if open_time == previous:
            raise ReplayDataError(
                f"{where}: duplicate timestamp; the previous row has the same "
                f"open time ({previous.isoformat(sep=' ')})"
            )
        if open_time < previous:
            raise ReplayDataError(
                f"{where}: timestamps move backwards; the previous row was "
                f"{previous.isoformat(sep=' ')}"
            )

    seconds = interval.total_seconds()
    if require_grid:
        midnight = open_time.replace(hour=0, minute=0, second=0, microsecond=0)
        offset = (open_time - midnight).total_seconds()
        if open_time.second or open_time.microsecond or offset % seconds:
            raise ReplayDataError(
                f"{where}: timestamp is not on the M15 bar-open grid "
                f"({int(seconds // 60)}-minute boundaries)"
            )


def validate_candle(
    candle: Candle | BidAskCandle,
    *,
    row_number: int = 0,
    previous: datetime | None = None,
    require_grid: bool = False,
    interval: timedelta = BAR_INTERVAL,
    validate_shape: bool = True,
) -> None:
    """Reject malformed or misordered rows instead of repairing them.

    Raises :class:`ReplayDataError` with the row number and the offending
    timestamp, so a corrupt historical file fails loudly at ingestion.

    ``previous`` (duplicate / backwards detection) is always checked.
    ``require_grid`` and ``validate_shape`` describe the historical *file*
    contract and are therefore enforced by :class:`CsvReplayFeed`; the
    in-memory adapter used by unit tests keeps its pre-existing fixtures, whose
    values are inputs to the tests rather than market data.
    """
    stamp = candle.open_time.isoformat(sep=" ")
    where = f"row {row_number} ({stamp})"
    validate_bar_open(
        candle.open_time,
        row_number=row_number,
        previous=previous,
        require_grid=require_grid,
        interval=interval,
    )
    if not validate_shape:
        return

    if isinstance(candle, BidAskCandle):
        for name, value in (
            ("bid_open", candle.bid_open),
            ("bid_high", candle.bid_high),
            ("bid_low", candle.bid_low),
            ("bid_close", candle.bid_close),
            ("ask_open", candle.ask_open),
            ("ask_high", candle.ask_high),
            ("ask_low", candle.ask_low),
            ("ask_close", candle.ask_close),
            ("spread_close", candle.spread_close),
        ):
            _check_finite(value, name, row_number, stamp)
        _validate_ohlc(
            "bid", candle.bid_open, candle.bid_high, candle.bid_low, candle.bid_close,
            row_number, stamp,
        )
        _validate_ohlc(
            "ask", candle.ask_open, candle.ask_high, candle.ask_low, candle.ask_close,
            row_number, stamp,
        )
        for low_name, high_name, low, high in (
            ("bid_open", "ask_open", candle.bid_open, candle.ask_open),
            ("bid_high", "ask_high", candle.bid_high, candle.ask_high),
            ("bid_low", "ask_low", candle.bid_low, candle.ask_low),
            ("bid_close", "ask_close", candle.bid_close, candle.ask_close),
        ):
            if low > high + SPREAD_TOLERANCE:
                raise ReplayDataError(
                    f"{where}: {low_name} ({low}) is above {high_name} ({high})"
                )
        gap = candle.ask_close - candle.bid_close
        if abs(candle.spread_close - gap) > SPREAD_TOLERANCE:
            raise ReplayDataError(
                f"{where}: spread_close {candle.spread_close} contradicts "
                f"ask_close - bid_close ({gap:.6f})"
            )
    else:
        for name, value in (
            ("open", candle.open), ("high", candle.high),
            ("low", candle.low), ("close", candle.close),
        ):
            _check_finite(value, name, row_number, stamp)
        _validate_ohlc(
            "candle", candle.open, candle.high, candle.low, candle.close,
            row_number, stamp,
        )


def _validate_ohlc(
    side: str, open_: float, high: float, low: float, close: float,
    row_number: int, stamp: str,
) -> None:
    where = f"row {row_number} ({stamp})"
    if high < low:
        raise ReplayDataError(f"{where}: {side} high {high} is below low {low}")
    if high + SPREAD_TOLERANCE < max(open_, close):
        raise ReplayDataError(
            f"{where}: {side} high {high} is below open/close "
            f"({open_}, {close})"
        )
    if low - SPREAD_TOLERANCE > min(open_, close):
        raise ReplayDataError(
            f"{where}: {side} low {low} is above open/close "
            f"({open_}, {close})"
        )


def _bar_open_price(candle: Candle | BidAskCandle) -> float:
    """The price a strategy may see at ``T``: the series bid open."""
    return candle.bid_open if isinstance(candle, BidAskCandle) else candle.open


# ---------------------------------------------------------------------------
# Feeds
# ---------------------------------------------------------------------------


class CsvReplayFeed:
    """Single-pass, strictly validated M15 CSV feed (the production path).

    ``events()`` reads exactly one row at a time and parses it in two stages.
    It yields the bar-open event after converting only the timestamp and the
    opening quotes, resumes only when the replay asks for the next event (i.e.
    after it has finished the bar-open processing), converts the remaining
    fields into the completed candle, and only then reads the following row.
    """

    def __init__(
        self,
        path: str | Path,
        *,
        instrument: str = "XAUUSD",
        expected_bars: int | None = None,
    ) -> None:
        self.path = Path(path)
        self.instrument = instrument
        self.rows_read = 0
        self.closes_parsed = 0
        self.bars_yielded = 0
        #: Row count reported by a separate metadata scan (the Web UI has one).
        #: A single-pass feed cannot know this without reading ahead.
        self.total_bars = expected_bars

    def events(self) -> Iterator[ReplayEvent]:
        if not self.path.exists():
            raise ReplayDataError(f"CSV file not found: {self.path}")

        with self.path.open("r", encoding="utf-8", newline="") as handle:
            reader = csv.reader(handle)
            header = next(reader, None)
            if header is None:
                raise ReplayDataError(f"{self.path.name}: the file is empty")
            bid_ask = header[0].strip() == "timestamp"
            if bid_ask and len(header) != 12:
                raise ReplayDataError(
                    f"{self.path.name}: expected the 12-column Bid/Ask header, "
                    f"found {len(header)} columns"
                )

            previous: datetime | None = None
            for row_number, fields in enumerate(reader, start=2):
                if not fields or not any(part.strip() for part in fields):
                    continue

                # -- open stage: timestamp, opening quotes and mode only -----
                values = [part.strip() for part in fields]
                self._check_width(values, row_number, bid_ask)
                head = self._parse_open(values, row_number, bid_ask)
                validate_bar_open(
                    head.open_time,
                    row_number=row_number,
                    previous=previous,
                    require_grid=True,
                )
                previous = head.open_time
                self.rows_read += 1
                yield BarOpenEvent(
                    open_time=head.open_time,
                    bid_open=head.bid_open,
                    ask_open=head.ask_open,
                    instrument=self.instrument,
                    is_bid_ask=head.is_bid_ask,
                    row_number=row_number,
                )

                # -- close stage: only now are H/L/C parsed and a candle built
                self.closes_parsed += 1
                candle = self._parse_close(head, values, row_number)
                validate_candle(candle, row_number=row_number, require_grid=False)
                self.bars_yielded += 1
                yield CompletedCandleEvent(
                    open_time=candle.open_time,
                    close_time=candle.open_time + BAR_INTERVAL,
                    candle=candle,
                    row_number=row_number,
                )

    def _check_width(
        self, values: Sequence[str], row_number: int, bid_ask: bool
    ) -> None:
        """The row width is mode information, so it belongs to the open stage."""
        expected = 12 if bid_ask else 5
        if len(values) < expected:
            raise ReplayDataError(
                f"{self.path.name}:{row_number}: expected at least {expected} "
                f"columns, got {len(values)}"
            )

    def _parse_open(
        self, values: Sequence[str], row_number: int, bid_ask: bool
    ) -> _BarOpen:
        """Open stage: convert the timestamp and the opening quotes, nothing else."""
        raw = values[0]
        try:
            moment = datetime.fromisoformat(raw) if bid_ask else parse_time(raw)
        except ValueError as exc:
            raise ReplayDataError(
                f"{self.path.name}:{row_number}: invalid timestamp {raw!r} ({exc})"
            ) from exc
        if moment.tzinfo is not None:
            moment = moment.replace(tzinfo=None) - moment.tzinfo.utcoffset(moment)
        where = f"{self.path.name}:{row_number} ({moment.isoformat(sep=' ')})"

        bid_open = self._open_price(values[1], "bid_open", where)
        ask_open = (
            self._open_price(values[6], "ask_open", where) if bid_ask else bid_open
        )
        return _BarOpen(
            open_time=moment,
            bid_open=bid_open,
            ask_open=ask_open,
            is_bid_ask=bid_ask,
        )

    @staticmethod
    def _open_price(text: str, name: str, where: str) -> float:
        try:
            value = _number(text)
        except ValueError as exc:
            raise ReplayDataError(
                f"{where}: invalid {name} {text!r} ({exc})"
            ) from exc
        if not math.isfinite(value):
            raise ReplayDataError(
                f"{where}: {name} is not a finite number ({text!r})"
            )
        return value

    def _parse_close(
        self, head: _BarOpen, values: Sequence[str], row_number: int
    ) -> Candle | BidAskCandle:
        """Close stage: convert High/Low/Close (and volume) and build the candle.

        Runs only after the replay has finished the bar-open processing, so no
        complete candle object exists while ``BarOpenEvent`` is being consumed.
        """
        where = f"{self.path.name}:{row_number} ({head.open_time.isoformat(sep=' ')})"
        try:
            if head.is_bid_ask:
                return BidAskCandle(
                    open_time=head.open_time,
                    bid_open=head.bid_open,
                    bid_high=_number(values[2]),
                    bid_low=_number(values[3]),
                    bid_close=_number(values[4]),
                    bid_volume=_number(values[5]) if values[5] else 0.0,
                    ask_open=head.ask_open,
                    ask_high=_number(values[7]),
                    ask_low=_number(values[8]),
                    ask_close=_number(values[9]),
                    ask_volume=_number(values[10]) if values[10] else 0.0,
                    spread_close=_number(values[11]),
                )
            return Candle(
                open_time=head.open_time,
                open=head.bid_open,
                high=_number(values[2]),
                low=_number(values[3]),
                close=_number(values[4]),
                volume=_number(values[5]) if len(values) > 5 and values[5] else 0.0,
            )
        except (ValueError, MarketDataError) as exc:
            raise ReplayDataError(f"{where}: invalid candle ({exc})") from exc


class MemoryReplayFeed:
    """In-memory adapter used by unit tests and inspection tools.

    It emits the same open/close event protocol, so the engine code path is
    identical, but it is never the production historical path: ``main`` and the
    Web UI runner feed :class:`CsvReplayFeed`.
    """

    def __init__(
        self, candles: Sequence[Candle | BidAskCandle], *, instrument: str = "XAUUSD"
    ) -> None:
        self._candles = list(candles)
        self.instrument = instrument
        self.rows_read = 0
        self.bars_yielded = 0
        self.total_bars = len(self._candles)

    def events(self) -> Iterator[ReplayEvent]:
        previous: datetime | None = None
        for index, candle in enumerate(self._candles, start=1):
            # Ordering and duplicate detection apply here too.  The OHLC shape
            # and M15 grid rules are properties of the historical file and are
            # enforced by CsvReplayFeed, the production path; fixtures pass
            # their own synthetic values.
            validate_candle(
                candle, row_number=index, previous=previous, validate_shape=False
            )
            previous = candle.open_time
            self.rows_read += 1
            self.bars_yielded += 1
            yield BarOpenEvent(
                open_time=candle.open_time,
                bid_open=_bar_open_price(candle),
                ask_open=(
                    candle.ask_open
                    if isinstance(candle, BidAskCandle)
                    else _bar_open_price(candle)
                ),
                instrument=self.instrument,
                is_bid_ask=isinstance(candle, BidAskCandle),
                row_number=index,
            )
            yield CompletedCandleEvent(
                open_time=candle.open_time,
                close_time=candle.open_time + BAR_INTERVAL,
                candle=candle,
                row_number=index,
            )


# ---------------------------------------------------------------------------
# Incremental Monthly / Weekly aggregation
# ---------------------------------------------------------------------------


@dataclass
class _Bucket:
    timeframe: Timeframe
    period_open: datetime
    open_time: datetime
    open: float
    high: float
    low: float
    close: float
    volume: float
    count: int
    partial: bool

    def absorb(self, candle: Candle | BidAskCandle) -> None:
        self.high = max(self.high, candle.high)
        self.low = min(self.low, candle.low)
        self.close = candle.close
        self.volume += candle.volume
        self.count += 1

    def as_candle(self) -> Candle:
        return Candle(
            open_time=self.open_time,
            open=self.open,
            high=self.high,
            low=self.low,
            close=self.close,
            volume=self.volume,
        )


class IncrementalPeriodAggregator:
    """Bounded-state Monthly/Weekly aggregation.

    Only the two active (forming) buckets and the two most recent closed
    ``LevelSet`` objects are retained.  A bucket is published exclusively from
    :meth:`advance_to`, which enforces ``period_end <= simulated_time`` — the
    same rule the old ``last_closed_candle`` selection used.
    """

    def __init__(
        self,
        instrument: str,
        calendar: SessionCalendar | None = None,
    ) -> None:
        self.instrument = instrument
        #: Optional session calendar.  When present, a leading bucket may be
        #: published if every expected trading date before the first bar is a
        #: calendar closure (e.g. the dataset starts Sunday evening after a
        #: Saturday 1 January).  Without a calendar the historical
        #: conservative rule is kept: any leading gap excludes the bucket.
        self.calendar = calendar
        self.leading_notes: dict[str, str] = {}
        self._active: dict[Timeframe, _Bucket | None] = {
            Timeframe.MONTHLY: None,
            Timeframe.WEEKLY: None,
        }
        self._published: dict[Timeframe, LevelSet | None] = {
            Timeframe.MONTHLY: None,
            Timeframe.WEEKLY: None,
        }
        self._seen_first: dict[Timeframe, bool] = {
            Timeframe.MONTHLY: False,
            Timeframe.WEEKLY: False,
        }
        self.published_count: dict[str, int] = {"MONTHLY": 0, "WEEKLY": 0}
        self.excluded_partial: dict[str, int] = {"MONTHLY": 0, "WEEKLY": 0}
        self.completed_bars = 0

    # -- published view ---------------------------------------------------
    @property
    def monthly(self) -> LevelSet | None:
        return self._published[Timeframe.MONTHLY]

    @property
    def weekly(self) -> LevelSet | None:
        return self._published[Timeframe.WEEKLY]

    def level_sets(self) -> tuple[LevelSet | None, LevelSet | None]:
        return self.monthly, self.weekly

    # -- lifecycle --------------------------------------------------------
    def add(self, candle: Candle | BidAskCandle) -> None:
        """Fold one *completed* M15 candle into the active period buckets."""
        self.completed_bars += 1
        for timeframe in (Timeframe.MONTHLY, Timeframe.WEEKLY):
            period_open = period_start(timeframe, candle.open_time)
            bucket = self._active[timeframe]
            if bucket is None:
                self._active[timeframe] = self._new_bucket(
                    timeframe, period_open, candle
                )
                continue
            if bucket.period_open != period_open:
                # A new period started without an explicit advance_to (only
                # possible when the clock jumped); finalise first.
                self._finalize(timeframe, bucket)
                self._active[timeframe] = self._new_bucket(
                    timeframe, period_open, candle
                )
                continue
            bucket.absorb(candle)

    def advance_to(self, when: datetime) -> None:
        """Publish every period that has provably ended at ``when``.

        This is the only place a ``LevelSet`` becomes visible, so a forming
        period's High/Low can never reach the strategy.
        """
        for timeframe in (Timeframe.MONTHLY, Timeframe.WEEKLY):
            bucket = self._active[timeframe]
            if bucket is None:
                continue
            if period_end(timeframe, bucket.open_time) <= when:
                self._finalize(timeframe, bucket)
                self._active[timeframe] = None

    def _new_bucket(
        self,
        timeframe: Timeframe,
        period_open: datetime,
        candle: Candle | BidAskCandle,
    ) -> _Bucket:
        first = not self._seen_first[timeframe]
        self._seen_first[timeframe] = True
        # Only the dataset's leading bucket can be partial (the CSV may begin
        # after the calendar period started).  Later buckets are complete: a
        # missing bar at a period start is a market closure, not missing data.
        partial = False
        if first and candle.open_time != period_open:
            missed = leading_period_gap(self.calendar, period_open, candle.open_time)
            partial = bool(missed)
            if partial:
                self.leading_notes[timeframe.value] = (
                    f"leading {timeframe.value} bucket {period_open.date().isoformat()} "
                    f"starts at {candle.open_time.isoformat(sep=' ')}; missed trading "
                    f"date(s): {', '.join(day.isoformat() for day in missed[:5])}"
                    + (" ..." if len(missed) > 5 else "")
                )
            else:
                self.leading_notes[timeframe.value] = (
                    f"leading {timeframe.value} bucket {period_open.date().isoformat()} "
                    "accepted: every earlier date was a calendar closure"
                )
        return _Bucket(
            timeframe=timeframe,
            period_open=period_open,
            open_time=candle.open_time,
            open=candle.open,
            high=candle.high,
            low=candle.low,
            close=candle.close,
            volume=candle.volume,
            count=1,
            partial=partial,
        )

    def _finalize(self, timeframe: Timeframe, bucket: _Bucket) -> None:
        name = timeframe.value
        if bucket.partial:
            # Warm-up history: the aggregate is provably incomplete, so it is
            # never published as a reference period.
            self.excluded_partial[name] += 1
            return
        self._published[timeframe] = compute_levels(
            bucket.as_candle(), timeframe, self.instrument
        )
        self.published_count[name] += 1

    # -- diagnostics ------------------------------------------------------
    def to_dict(self) -> dict[str, object]:
        return {
            "completed_bars": self.completed_bars,
            "published": dict(self.published_count),
            "excluded_leading_partial": dict(self.excluded_partial),
            "leading_notes": dict(self.leading_notes),
            "monthly_period": self.monthly.period if self.monthly else None,
            "weekly_period": self.weekly.period if self.weekly else None,
        }
