"""Reclassify every dataset weekday by *quote availability* at the EOD deadline.

The earlier closure report classified dates by the presence of a candle whose
OPEN timestamp fell inside the 16:45-17:00 window.  Timestamps are candle open
times, so that test was wrong: a 16:30 bar completes at 16:45 and supplies the
exact quote the deadline needs.

This script keeps the calendar and the quote model separate:

* the calendar decides the scheduled deadline (regular close, early close, or
  no session at all);
* the dataset decides whether a completed Bid/Ask quote existed at or before
  that instant, and how old it was.

Nothing here feeds back into the engine, and no date is relabelled as a holiday
because its rows are missing.  Output goes to ``diagnostics/`` so official
reports are never overwritten.
"""

from __future__ import annotations

import argparse
import csv
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from xauusd_bot.session_calendar import _parse_clock, build_calendar
from xauusd_bot.webui.broker_profile import BrokerProfileStore, apply_broker_profile
from xauusd_bot.config import load_settings

REGULAR_CLOSE_QUOTE_AVAILABLE = "REGULAR_CLOSE_QUOTE_AVAILABLE"
PREVIOUS_BAR_CLOSE_AVAILABLE = "PREVIOUS_BAR_CLOSE_AVAILABLE"
EXPLICIT_HOLIDAY = "EXPLICIT_HOLIDAY"
EXPLICIT_EARLY_CLOSE = "EXPLICIT_EARLY_CLOSE"
DATA_GAP_AT_DEADLINE = "DATA_GAP_AT_DEADLINE"
STALE_QUOTE_AT_DEADLINE = "STALE_QUOTE_AT_DEADLINE"
NO_SESSION_SCHEDULED = "NO_SESSION_SCHEDULED"
UNKNOWN_CALENDAR_STATUS = "UNKNOWN_CALENDAR_STATUS"


def load_closes(path: Path, zone: ZoneInfo) -> dict[date, list[tuple[datetime, float, float]]]:
    """(close_time_utc, bid_close, ask_close) per local date."""
    rows: dict[date, list[tuple[datetime, float, float]]] = defaultdict(list)
    with path.open("r", encoding="utf-8", newline="") as handle:
        reader = csv.reader(handle)
        next(reader, None)
        for row in reader:
            stamp = datetime.fromisoformat(row[0])
            if stamp.tzinfo is None:
                stamp = stamp.replace(tzinfo=ZoneInfo("UTC"))
            close_time = stamp + timedelta(minutes=15)
            rows[stamp.astimezone(zone).date()].append(
                (close_time.astimezone(zone), float(row[4]), float(row[8]))
            )
    return rows


def classify_day(
    calendar: Any,
    day: date,
    closes: list[tuple[datetime, float, float]],
    previous: set[date],
) -> dict[str, object]:
    entry = calendar.status_for(day)
    deadline = calendar.deadline_for(day)
    base = {
        "date": day.isoformat(),
        "weekday": day.strftime("%a"),
        "calendar_status": entry.status,
        "calendar_source": entry.source,
        "calendar_confirmed": entry.confirmed,
        "calendar_description": entry.description,
        "previously_flagged": day in previous,
    }
    if deadline is None:
        return {
            **base,
            "classification": (
                EXPLICIT_HOLIDAY if day.weekday() < 5 else NO_SESSION_SCHEDULED
            ),
            "deadline_local": None,
            "quote_close_local": None,
            "quote_age_seconds": None,
            "bars": len(closes),
            "note": "calendar schedules no session; no EOD quote is required",
        }
    if not closes:
        return {
            **base,
            "classification": UNKNOWN_CALENDAR_STATUS,
            "deadline_local": deadline.deadline_local.isoformat(),
            "quote_close_local": None,
            "quote_age_seconds": None,
            "bars": 0,
            "note": "calendar expects a session but the dataset has no bars",
        }
    eligible = [item for item in closes if item[0] <= deadline.deadline_local]
    if not eligible:
        return {
            **base,
            "classification": DATA_GAP_AT_DEADLINE,
            "deadline_local": deadline.deadline_local.isoformat(),
            "quote_close_local": None,
            "quote_age_seconds": None,
            "bars": len(closes),
            "note": "every bar closes after the deadline",
        }
    quote_time, _bid, _ask = max(eligible, key=lambda item: item[0])
    age = (deadline.deadline_local - quote_time).total_seconds()
    if age > calendar.max_quote_age_seconds:
        classification = STALE_QUOTE_AT_DEADLINE
    elif deadline.status == "EARLY_CLOSE":
        classification = EXPLICIT_EARLY_CLOSE
    elif any(
        item[0] - timedelta(minutes=15) == deadline.deadline_local for item in eligible
    ):
        classification = REGULAR_CLOSE_QUOTE_AVAILABLE
    else:
        classification = PREVIOUS_BAR_CLOSE_AVAILABLE
    return {
        **base,
        "classification": classification,
        "deadline_local": deadline.deadline_local.isoformat(),
        "quote_close_local": quote_time.isoformat(),
        "quote_age_seconds": age,
        "bars": len(closes),
        "note": "",
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--csv", default="XAUUSD_15m.csv")
    parser.add_argument("--profile", default="state/broker_simulation_profile.json")
    parser.add_argument("--config", default="config/default.yaml")
    parser.add_argument("--previous-flags", default="reports/dataset_closures.csv")
    parser.add_argument("--out-dir", default="diagnostics")
    args = parser.parse_args(argv)

    settings = apply_broker_profile(
        load_settings(args.config), BrokerProfileStore(Path(args.profile)).load()
    )
    calendar = build_calendar(settings.execution)
    if calendar is None:
        raise SystemExit("the profile has no enabled session calendar")
    zone = ZoneInfo(calendar.timezone)
    closes = load_closes(Path(args.csv), zone)
    previous: set[date] = set()
    flags = Path(args.previous_flags)
    if flags.exists():
        with flags.open("r", encoding="utf-8", newline="") as handle:
            for row in csv.DictReader(handle):
                if row.get("kind") and row["kind"] != "normal":
                    previous.add(date.fromisoformat(row["date"]))

    first, last = min(closes), max(closes)
    rows: list[dict[str, object]] = []
    day = first
    while day <= last:
        if day.weekday() < 5:
            rows.append(classify_day(calendar, day, closes.get(day, []), previous))
        day += timedelta(days=1)

    out = Path(args.out_dir)
    out.mkdir(parents=True, exist_ok=True)
    target = out / "eod_date_classification.csv"
    fields = [
        "date", "weekday", "classification", "calendar_status", "calendar_source",
        "calendar_confirmed", "calendar_description", "previously_flagged",
        "deadline_local", "quote_close_local", "quote_age_seconds", "bars", "note",
    ]
    with target.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=fields, lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)

    counts = Counter(str(row["classification"]) for row in rows)
    flagged = [row for row in rows if row["previously_flagged"]]
    flagged_counts = Counter(str(row["classification"]) for row in flagged)
    print(f"calendar      : {calendar.timezone} close {calendar.close_time} buffer {calendar.buffer_minutes}m")
    print(f"calendar hash : {calendar.fingerprint()}")
    print(f"weekdays      : {len(rows)}  -> {target}")
    for name, count in sorted(counts.items()):
        print(f"  {name:<32} {count}")
    print(f"previously flagged dates: {len(flagged)}")
    for name, count in sorted(flagged_counts.items()):
        print(f"  {name:<32} {count}")
    print("probes:")
    for probe in ("2005-03-18", "2013-05-31", "2014-11-03", "2024-12-24", "2024-11-28"):
        match = next((row for row in rows if row["date"] == probe), None)
        if match:
            print(
                f"  {probe}: {match['classification']} "
                f"(calendar {match['calendar_status']}, quote age {match['quote_age_seconds']}, "
                f"previously flagged {match['previously_flagged']})"
            )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
