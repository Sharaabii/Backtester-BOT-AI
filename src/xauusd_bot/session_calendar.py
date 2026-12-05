"""Deterministic broker session calendar and EOD deadline scheduler.

The calendar is an *external simulation input*: it is built from the saved
broker-simulation profile (or, optionally, from rule-based US market holidays)
before the replay starts.  It never inspects prices or the dataset, so it
cannot leak future information into a decision.

Every scheduled event is derived from the calendar, not from the presence of a
candle whose open timestamp happens to equal the flatten deadline.  A deadline
is an instant; the replay supplies the latest *completed* Bid/Ask quote at or
before that instant, subject to an explicit maximum quote age.

All scheduled events are computed in the configured IANA timezone (so DST is
handled by ``zoneinfo``) and compared internally in UTC.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta, timezone
from typing import Iterable, Iterator, Mapping, Sequence
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

#: Status of one calendar date.
STATUS_REGULAR = "REGULAR"
STATUS_EARLY_CLOSE = "EARLY_CLOSE"
STATUS_CLOSED = "CLOSED"

#: Provenance labels.  Nothing in this module claims a verified broker term.
SOURCE_RULE = "rule_based_us_market_calendar"
SOURCE_PROFILE = "broker_simulation_profile"
SOURCE_USER = "user_confirmed"

#: What the replay does when a scheduled flat deadline has no quote inside the
#: configured maximum age while a position is still open.
#: ``abort`` is the fail-safe default (stop the replay, keep the position and
#: every fill in the audit).  ``close_at_last_quote`` is the explicit
#: manual-backtest policy: the session-flat contract still wins, the position is
#: liquidated at the newest Bid/Ask quote at or before the deadline, and the exit
#: is flagged as degraded because that quote is older than the tolerance.
POLICY_ABORT = "abort"
POLICY_CLOSE_AT_LAST_QUOTE = "close_at_last_quote"
STALE_QUOTE_POLICIES = (POLICY_ABORT, POLICY_CLOSE_AT_LAST_QUOTE)

BAR_MINUTES = 15

_CLOSED = "CLOSED"
_EARLY = "EARLY_CLOSE"


class CalendarError(ValueError):
    """The configured session calendar is internally inconsistent."""


def _parse_clock(text: str) -> time:
    if not isinstance(text, str) or len(text) != 5 or text[2] != ":":
        raise CalendarError(f"clock {text!r} must use HH:MM")
    try:
        hour, minute = int(text[:2]), int(text[3:])
    except ValueError as exc:  # pragma: no cover - guarded by the shape check
        raise CalendarError(f"clock {text!r} must use HH:MM") from exc
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        raise CalendarError(f"clock {text!r} must use HH:MM")
    return time(hour, minute)


def _minutes(value: time) -> int:
    return value.hour * 60 + value.minute


def _nth_weekday(year: int, month: int, weekday: int, nth: int) -> date:
    """Nth (1-based) ``weekday`` of a month."""
    first = date(year, month, 1)
    offset = (weekday - first.weekday()) % 7
    return first + timedelta(days=offset + 7 * (nth - 1))


def _last_weekday(year: int, month: int, weekday: int) -> date:
    if month == 12:
        last = date(year + 1, 1, 1) - timedelta(days=1)
    else:
        last = date(year, month + 1, 1) - timedelta(days=1)
    return last - timedelta(days=(last.weekday() - weekday) % 7)


def _observed(day: date) -> date:
    """US market convention: Saturday -> Friday, Sunday -> Monday."""
    if day.weekday() == 5:
        return day - timedelta(days=1)
    if day.weekday() == 6:
        return day + timedelta(days=1)
    return day


def _good_friday(year: int) -> date:
    """Gregorian Easter (anonymous algorithm) minus two days."""
    a = year % 19
    b, c = divmod(year, 100)
    d, e = divmod(b, 4)
    f = (b + 8) // 25
    g = (b - f + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i, k = divmod(c, 4)
    l = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * l) // 451
    month, day = divmod(h + l - 7 * m + 114, 31)
    return date(year, month, day + 1) - timedelta(days=2)


def rule_based_holidays(start_year: int, end_year: int) -> dict[date, str]:
    """Full-day US market closures, by rule.

    These are *calendar assumptions*, not verified XAUUSD broker hours.  They
    exist so a replay has an explicit, reviewable schedule instead of inferring
    holidays from missing dataset rows.
    """
    found: dict[date, str] = {}
    for year in range(start_year, end_year + 1):
        entries = {
            _observed(date(year, 1, 1)): "New Year's Day",
            _nth_weekday(year, 1, 0, 3): "Martin Luther King Jr. Day",
            _nth_weekday(year, 2, 0, 3): "Washington's Birthday",
            _good_friday(year): "Good Friday",
            _last_weekday(year, 5, 0): "Memorial Day",
            _observed(date(year, 7, 4)): "Independence Day",
            _nth_weekday(year, 9, 0, 1): "Labor Day",
            _nth_weekday(year, 11, 3, 4): "Thanksgiving Day",
            _observed(date(year, 12, 25)): "Christmas Day",
        }
        if year >= 2022:
            entries[_observed(date(year, 6, 19))] = "Juneteenth"
        for day, name in entries.items():
            found[day] = name
    return found


def rule_based_early_closes(start_year: int, end_year: int) -> dict[date, str]:
    """Shortened US sessions (13:30 close assumption, unverified).

    CME metals shorten the session on the day after Thanksgiving, on July 3
    when it is a trading day and on Christmas Eve.  The exact clock differs per
    product and is *not* verified here; the profile records it as an assumption
    and the UI shows the warning.
    """
    found: dict[date, str] = {}
    for year in range(start_year, end_year + 1):
        thanksgiving = _nth_weekday(year, 11, 3, 4)
        after = thanksgiving + timedelta(days=1)
        if after.weekday() < 5:
            found[after] = "Day after Thanksgiving"
        july_third = date(year, 7, 3)
        if july_third.weekday() < 5:
            found[july_third] = "Independence Day eve"
        christmas_eve = date(year, 12, 24)
        if christmas_eve.weekday() < 5:
            found[christmas_eve] = "Christmas Eve"
    return found


@dataclass(frozen=True)
class CalendarOverride:
    """One explicit full-day closure or early close."""

    day: date
    status: str
    close_time: str | None = None
    buffer_minutes: int | None = None
    description: str = ""
    source: str = SOURCE_PROFILE
    confirmed: bool = False

    def to_dict(self) -> dict[str, object]:
        return {
            "date": self.day.isoformat(),
            "status": self.status,
            "close_time": self.close_time,
            "buffer_minutes": self.buffer_minutes,
            "description": self.description,
            "source": self.source,
            "confirmed": self.confirmed,
        }


@dataclass(frozen=True)
class ScheduledDeadline:
    """One mandatory flat-before-close instant for one trading date."""

    session_date: date
    status: str  # REGULAR | EARLY_CLOSE
    timezone: str
    close_local: datetime
    deadline_local: datetime
    deadline_utc: datetime
    buffer_minutes: int
    description: str = ""
    source: str = SOURCE_PROFILE
    confirmed: bool = False

    def to_dict(self) -> dict[str, object]:
        return {
            "session_date": self.session_date.isoformat(),
            "status": self.status,
            "timezone": self.timezone,
            "close_local": self.close_local.isoformat(),
            "deadline_local": self.deadline_local.isoformat(),
            "deadline_utc": self.deadline_utc.astimezone(timezone.utc).isoformat(),
            "buffer_minutes": self.buffer_minutes,
            "description": self.description,
            "source": self.source,
            "confirmed": self.confirmed,
        }


@dataclass(frozen=True)
class CalendarStatus:
    """How one local date is classified by the calendar (no prices involved)."""

    day: date
    status: str
    close_time: str | None
    buffer_minutes: int
    description: str = ""
    source: str = ""
    confirmed: bool = False


@dataclass
class SessionCalendar:
    """Timezone-aware schedule with explicit overrides and rule expansion."""

    timezone: str = "America/New_York"
    open_time: str = "18:00"
    close_time: str = "17:00"
    buffer_minutes: int = 15
    weekdays: tuple[int, ...] = (0, 1, 2, 3, 4)
    daily_breaks: tuple[tuple[str, str], ...] = ()
    max_quote_age_seconds: float = 0.0
    stale_quote_policy: str = "abort"
    overrides: dict[date, CalendarOverride] = field(default_factory=dict)
    use_rule_calendar: bool = False
    rule_start_year: int = 2000
    rule_end_year: int = 2100
    calendar_source: str = SOURCE_PROFILE

    # -- construction ----------------------------------------------------
    def __post_init__(self) -> None:
        try:
            self.zone = ZoneInfo(self.timezone)
        except (ZoneInfoNotFoundError, ValueError) as exc:
            raise CalendarError(f"unknown IANA session timezone: {self.timezone!r}") from exc
        self._open = _parse_clock(self.open_time)
        self._close = _parse_clock(self.close_time)
        if self.close_time[:2] == "00" and self.close_time != "00:00":
            raise CalendarError("session close must use HH:MM")
        if self.buffer_minutes < 0:
            raise CalendarError("flat buffer must not be negative")
        if _minutes(self._close) - self.buffer_minutes < 0:
            raise CalendarError("flat buffer would start before midnight")
        if not self.weekdays:
            raise CalendarError("at least one trading weekday is required")
        if any(day not in range(7) for day in self.weekdays):
            raise CalendarError("trading weekdays must be 0=Monday .. 6=Sunday")
        self.weekdays = tuple(sorted(set(self.weekdays)))
        self.stale_quote_policy = str(
            self.stale_quote_policy or POLICY_ABORT
        ).strip().lower()
        if self.stale_quote_policy not in STALE_QUOTE_POLICIES:
            raise CalendarError(
                "stale_quote_policy must be one of "
                + ", ".join(repr(value) for value in STALE_QUOTE_POLICIES)
            )
        breaks: list[tuple[time, time]] = []
        for start_text, end_text in self.daily_breaks:
            start, end = _parse_clock(start_text), _parse_clock(end_text)
            if start >= end:
                raise CalendarError("a daily break must start before it ends")
            breaks.append((start, end))
        self._breaks = tuple(breaks)
        self._holidays: dict[date, str] = {}
        self._early: dict[date, tuple[str, int, str, str, bool]] = {}
        if self.use_rule_calendar:
            for day, name in rule_based_holidays(self.rule_start_year, self.rule_end_year).items():
                self._holidays[day] = name
            for day, name in rule_based_early_closes(self.rule_start_year, self.rule_end_year).items():
                self._early[day] = ("13:30", self.buffer_minutes, name, SOURCE_RULE, False)
        # Explicit entries win, whatever their origin.
        for day, entry in self.overrides.items():
            if entry.status == _CLOSED:
                self._holidays[day] = entry.description or "Explicit closure"
                self._early.pop(day, None)
            elif entry.status == _EARLY:
                self._holidays.pop(day, None)
                self._early[day] = (
                    entry.close_time or self.close_time,
                    entry.buffer_minutes if entry.buffer_minutes is not None else self.buffer_minutes,
                    entry.description or "Explicit early close",
                    entry.source,
                    entry.confirmed,
                )
            else:
                raise CalendarError(f"unsupported calendar status: {entry.status!r}")
        # Escalate to error only when an explicitly configured deadline is not
        # on the M15 grid; the engine documents the conservative quote model.
        for day, (close_text, buffer, *_rest) in self._early.items():
            close = _parse_clock(close_text)
            if (_minutes(close) - buffer) % BAR_MINUTES:
                raise CalendarError(
                    f"early close {day} close {close_text} minus {buffer}m buffer "
                    "is not on the M15 grid"
                )

    @classmethod
    def from_profile(cls, session: Mapping[str, object]) -> "SessionCalendar":
        """Build from the saved broker-simulation session block."""
        if not isinstance(session, Mapping):
            raise CalendarError("session configuration must be an object")
        calendar = session.get("calendar") or {}
        if not isinstance(calendar, Mapping):
            raise CalendarError("session.calendar must be an object")
        overrides: dict[date, CalendarOverride] = {}
        for raw in calendar.get("holidays") or []:
            if not isinstance(raw, Mapping):
                raise CalendarError("calendar.holidays entries must be objects")
            day = _as_date(raw.get("date"))
            if day in overrides:
                raise CalendarError(f"duplicate calendar entry for {day}")
            overrides[day] = CalendarOverride(
                day=day,
                status=_CLOSED,
                description=str(raw.get("description") or ""),
                source=str(raw.get("source") or SOURCE_PROFILE),
                confirmed=bool(raw.get("confirmed", False)),
            )
        for raw in calendar.get("early_closes") or []:
            if not isinstance(raw, Mapping):
                raise CalendarError("calendar.early_closes entries must be objects")
            day = _as_date(raw.get("date"))
            if day in overrides:
                raise CalendarError(f"duplicate calendar entry for {day}")
            close_text = raw.get("close_time")
            overrides[day] = CalendarOverride(
                day=day,
                status=_EARLY,
                close_time=str(close_text) if close_text else None,
                buffer_minutes=(
                    int(raw["buffer_minutes"]) if raw.get("buffer_minutes") is not None else None
                ),
                description=str(raw.get("description") or ""),
                source=str(raw.get("source") or SOURCE_PROFILE),
                confirmed=bool(raw.get("confirmed", False)),
            )
        breaks_raw = session.get("daily_breaks") or []
        if not isinstance(breaks_raw, Sequence):
            raise CalendarError("session.daily_breaks must be a list")
        breaks: list[tuple[str, str]] = []
        for raw in breaks_raw:
            if not isinstance(raw, Mapping):
                raise CalendarError("daily break entries must be objects")
            breaks.append((str(raw.get("start")), str(raw.get("end"))))
        weekdays = tuple(int(day) for day in (session.get("close_days") or (0, 1, 2, 3, 4)))
        max_age = session.get("max_quote_age_seconds", 0)
        return cls(
            timezone=str(session.get("timezone") or "America/New_York"),
            open_time=str(session.get("open_time") or "18:00"),
            close_time=str(session.get("close_time") or "17:00"),
            buffer_minutes=int(session.get("flat_buffer_minutes", 15)),
            weekdays=weekdays,
            daily_breaks=tuple(breaks),
            max_quote_age_seconds=float(max_age or 0.0),
            stale_quote_policy=str(session.get("stale_quote_policy") or "abort"),
            overrides=overrides,
            use_rule_calendar=bool(calendar.get("use_us_market_rules", False)),
            rule_start_year=int(calendar.get("rule_start_year", 2000)),
            rule_end_year=int(calendar.get("rule_end_year", 2100)),
            calendar_source=SOURCE_PROFILE if overrides else (
                SOURCE_RULE if calendar.get("use_us_market_rules") else SOURCE_PROFILE
            ),
        )

    # -- queries ---------------------------------------------------------
    def status_for(self, day: date) -> CalendarStatus:
        if day in self._holidays:
            return CalendarStatus(
                day, _CLOSED, None, self.buffer_minutes,
                self._holidays[day], SOURCE_RULE if self.use_rule_calendar else SOURCE_PROFILE,
                False,
            )
        if day in self._early:
            close_text, buffer, description, source, confirmed = self._early[day]
            return CalendarStatus(day, _EARLY, close_text, buffer, description, source, confirmed)
        if day.weekday() not in self.weekdays:
            return CalendarStatus(day, _CLOSED, None, self.buffer_minutes, "Not a trading weekday", SOURCE_PROFILE, True)
        return CalendarStatus(day, STATUS_REGULAR, self.close_time, self.buffer_minutes, "", SOURCE_PROFILE, False)

    def is_trading_day(self, day: date) -> bool:
        return self.status_for(day).status != _CLOSED

    def deadline_for(self, day: date) -> ScheduledDeadline | None:
        status = self.status_for(day)
        if status.status == _CLOSED:
            return None
        close_text = status.close_time or self.close_time
        close_clock = _parse_clock(close_text)
        buffer = status.buffer_minutes
        close_local = datetime.combine(day, close_clock, tzinfo=self.zone)
        deadline_local = close_local - timedelta(minutes=buffer)
        return ScheduledDeadline(
            session_date=day,
            status=STATUS_EARLY_CLOSE if status.status == _EARLY else STATUS_REGULAR,
            timezone=self.timezone,
            close_local=close_local,
            deadline_local=deadline_local,
            deadline_utc=deadline_local.astimezone(timezone.utc),
            buffer_minutes=buffer,
            description=status.description,
            source=status.source,
            confirmed=status.confirmed,
        )

    def deadlines(self, start_utc: datetime, end_utc: datetime) -> Iterator[ScheduledDeadline]:
        """Every scheduled deadline whose instant lies in ``[start, end]``."""
        start = _as_utc(start_utc)
        end = _as_utc(end_utc)
        first = (start - timedelta(days=2)).astimezone(self.zone).date()
        last = (end + timedelta(days=2)).astimezone(self.zone).date()
        day = first
        while day <= last:
            deadline = self.deadline_for(day)
            if deadline is not None and start <= deadline.deadline_utc <= end:
                yield deadline
            day += timedelta(days=1)

    def closed_window(self, local_dt: datetime) -> bool:
        """True when the market is closed at this local instant.

        Closed windows are ``[close, reopen)`` on trading dates and the whole
        pre-reopen part of a non-trading date.  The reopen clock is the
        configured session open (18:00 for the current profile).
        """
        day = local_dt.date()
        status = self.status_for(day)
        clock = local_dt.time()
        reopen = self._open
        if status.status == _CLOSED:
            # No session at all before the evening reopen.
            return clock < reopen
        close = _parse_clock(status.close_time or self.close_time)
        if close <= reopen:
            closed = close <= clock < reopen
        else:  # session that closes after midnight
            closed = clock >= close or clock < reopen
        if closed:
            return True
        for start, end in self._breaks:
            if start <= clock < end:
                return True
        return False

    def trading_days(self, start: date, end: date) -> Iterator[date]:
        day = start
        while day <= end:
            if self.is_trading_day(day):
                yield day
            day += timedelta(days=1)

    def describe(self) -> dict[str, object]:
        return {
            "timezone": self.timezone,
            "open_time": self.open_time,
            "close_time": self.close_time,
            "buffer_minutes": self.buffer_minutes,
            "weekdays": list(self.weekdays),
            "daily_breaks": [[a, b] for a, b in self.daily_breaks],
            "max_quote_age_seconds": self.max_quote_age_seconds,
            "stale_quote_policy": self.stale_quote_policy,
            "degraded_exit_allowed": self.stale_quote_policy == POLICY_CLOSE_AT_LAST_QUOTE,
            "use_us_market_rules": self.use_rule_calendar,
            "rule_years": [self.rule_start_year, self.rule_end_year],
            "holidays": len(self._holidays),
            "early_closes": len(self._early),
            "explicit_entries": len(self.overrides),
            "label": "SIMULATED / NOT VERIFIED AGAINST A REAL BROKER",
        }

    def fingerprint(self) -> str:
        payload = {
            "timezone": self.timezone,
            "open": self.open_time,
            "close": self.close_time,
            "buffer": self.buffer_minutes,
            "weekdays": list(self.weekdays),
            "breaks": [[a, b] for a, b in self.daily_breaks],
            "max_age": self.max_quote_age_seconds,
            "policy": self.stale_quote_policy,
            "rules": [self.use_rule_calendar, self.rule_start_year, self.rule_end_year],
            "overrides": [
                entry.to_dict() for _, entry in sorted(self.overrides.items())
            ],
        }
        return hashlib.sha256(
            json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest()

    def warnings(self) -> list[str]:
        messages = ["Session calendar is SIMULATED / NOT VERIFIED AGAINST A REAL BROKER."]
        if self.use_rule_calendar:
            messages.append(
                "Holiday and early-close dates are generated from rule-based US market "
                "assumptions, not from a broker schedule; confirm them before live use."
            )
        unconfirmed = [entry for entry in self.overrides.values() if not entry.confirmed]
        if unconfirmed:
            messages.append(
                f"{len(unconfirmed)} explicit calendar date(s) are unconfirmed simulation assumptions."
            )
        if self.max_quote_age_seconds > 0:
            messages.append(
                f"EOD exits may use a quote up to {self.max_quote_age_seconds:g}s old "
                "(explicit experimental tolerance, not an exact-deadline quote)."
            )
        if self.stale_quote_policy == POLICY_CLOSE_AT_LAST_QUOTE:
            messages.append(
                "Stale-quote policy 'close_at_last_quote' is enabled: when a flatten "
                "deadline has no quote inside the maximum age and a position is still "
                "open, it is closed at the newest earlier Bid/Ask quote and the exit is "
                "flagged as degraded. That is a manual-backtest approximation, not an "
                "exact deadline fill."
            )
        # The regular-session deadline is the one the replay relies on; an
        # explicit early close is already rejected at construction time when it
        # is off the grid.
        if (_minutes(self._close) - self.buffer_minutes) % BAR_MINUTES:
            messages.append(
                "The flatten deadline is not aligned to the M15 grid; exact intrabar "
                "execution would require tick data. The replay uses the conservative "
                "last-available-quote model."
            )
        return messages


def leading_period_gap(
    calendar: SessionCalendar | None,
    period_open: datetime,
    first_bar: datetime,
) -> list[date]:
    """Trading dates a leading dataset period is missing, per the calendar.

    A leading Monthly/Weekly bucket can only be published when every expected
    *trading date* between the period start and the first available bar is a
    calendar closure.  An empty list therefore means "nothing was traded that
    we are missing".  ``None`` keeps the conservative historical behaviour:
    the caller treats the gap as unproven and excludes the bucket.

    Intraday clock differences (for example a Sunday reopening that the
    dataset records before the configured reopen hour) are deliberately not
    counted here: they do not remove a whole trading date from the period.
    """
    if calendar is None:
        return [period_open.date()]
    start_day = period_open.date()
    first_day = first_bar.date()
    if first_day <= start_day:
        return []
    missed: list[date] = []
    day = start_day
    while day < first_day:
        if calendar.is_trading_day(day):
            missed.append(day)
        day += timedelta(days=1)
    return missed



def _as_date(value: object) -> date:
    if isinstance(value, date):
        return value
    if not isinstance(value, str):
        raise CalendarError(f"calendar date {value!r} must be an ISO date string")
    try:
        return date.fromisoformat(value)
    except ValueError as exc:
        raise CalendarError(f"calendar date {value!r} must use YYYY-MM-DD") from exc


def _as_utc(moment: datetime) -> datetime:
    if moment.tzinfo is None:
        return moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(timezone.utc)


@dataclass(frozen=True)
class QuoteSnapshot:
    """Latest executable Bid/Ask quote known at a point in the replay."""

    timestamp: datetime  # UTC
    bid: float
    ask: float
    source: str  # "bar_open" | "bar_close"
    candle_open: datetime
    real_bid_ask: bool = True

    def to_dict(self) -> dict[str, object]:
        return {
            "timestamp": self.timestamp.astimezone(timezone.utc).isoformat(),
            "bid": self.bid,
            "ask": self.ask,
            "source": self.source,
            "candle_open": self.candle_open.isoformat(sep=" "),
            "real_bid_ask": self.real_bid_ask,
        }


def quote_age_seconds(deadline_utc: datetime, quote: QuoteSnapshot) -> float:
    return (_as_utc(deadline_utc) - _as_utc(quote.timestamp)).total_seconds()


def build_calendar(execution: object) -> SessionCalendar | None:
    """Build the calendar for a Settings.execution block (None if disabled)."""
    enabled = bool(getattr(execution, "eod_close_enabled", False))
    if not enabled:
        return None
    raw = getattr(execution, "session_calendar", None)
    if raw:
        session = dict(raw)
        session.setdefault("enabled", True)
        session.setdefault(
            "timezone", getattr(execution, "broker_server_timezone", None) or "America/New_York"
        )
        session.setdefault("close_time", getattr(execution, "broker_server_close_time", None) or "17:00")
        session.setdefault(
            "flat_buffer_minutes", int(getattr(execution, "eod_close_buffer_minutes", 15))
        )
        session.setdefault("close_days", tuple(getattr(execution, "eod_close_days", (0, 1, 2, 3, 4))))
        session.setdefault(
            "max_quote_age_seconds", float(getattr(execution, "eod_max_quote_age_seconds", 0.0))
        )
        return SessionCalendar.from_profile(session)
    timezone_name = getattr(execution, "broker_server_timezone", None)
    close_time = getattr(execution, "broker_server_close_time", None)
    if not timezone_name or not close_time:
        return None
    return SessionCalendar(
        timezone=str(timezone_name),
        close_time=str(close_time),
        buffer_minutes=int(getattr(execution, "eod_close_buffer_minutes", 15)),
        weekdays=tuple(getattr(execution, "eod_close_days", (0, 1, 2, 3, 4))),
        max_quote_age_seconds=float(getattr(execution, "eod_max_quote_age_seconds", 0.0)),
    )
