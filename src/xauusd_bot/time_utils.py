"""Timezone conversion helpers for user inputs and presentation.

The engine and CSV source timestamps remain UTC.  Naive datetimes entering the
public CLI/Web UI are interpreted in the configured display timezone; aware
values are converted to UTC.  This prevents the host OS timezone from silently
changing a backtest window.
"""

from __future__ import annotations

from datetime import datetime, time, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


def parse_user_datetime(
    value: str,
    display_timezone: str,
    *,
    end_of_day: bool = False,
) -> datetime:
    """Parse an ISO date/time and return naive UTC.

    Date-only values denote an inclusive local calendar day.  A date-only end
    is expanded to 23:59:59 in the selected display timezone before conversion.
    Naive timestamps are also interpreted in that timezone.  Explicit offsets
    always take precedence.
    """
    try:
        zone = ZoneInfo(display_timezone)
    except ZoneInfoNotFoundError as exc:
        raise ValueError(f"unknown display timezone: {display_timezone}") from exc

    text = value.strip()
    parsed = datetime.fromisoformat(text)
    if len(text) == 10:
        parsed = datetime.combine(
            parsed.date(), time(23, 59, 59) if end_of_day else time.min
        )
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=zone)
    return parsed.astimezone(timezone.utc).replace(tzinfo=None)


def as_utc_aware(value: datetime) -> datetime:
    """Treat a naive engine datetime as UTC and return an aware UTC datetime."""
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def format_user_datetime(value: datetime | str | None, display_timezone: str) -> str:
    """Format a UTC engine timestamp in the configured display timezone."""
    if value is None:
        return "N/A"
    parsed = datetime.fromisoformat(value) if isinstance(value, str) else value
    zone = ZoneInfo(display_timezone)
    return as_utc_aware(parsed).astimezone(zone).strftime("%Y-%m-%d %H:%M:%S %z")
