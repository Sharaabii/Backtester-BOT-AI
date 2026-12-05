"""List dataset market-closure dates and the closure-free ranges between them.

The engine aborts a replay with ``SessionCloseMissed`` when the configured
pre-close flat window contains no bar while a position or pending order is
still open.  This script finds, from the dataset itself, every weekday whose
data has no bar inside that window.  Those dates are the only places a replay
can abort, so the maximal runs of dates between them are the ranges that can
complete on their own.

Usage (from the project root):

    ./.venv/Scripts/python.exe scripts/dataset_closures.py
    ./.venv/Scripts/python.exe scripts/dataset_closures.py --csv XAUUSD_15m.csv \\
        --close 17:00 --buffer 15 --out-dir reports

The output is written to ``reports/dataset_closures.csv`` (one row per
obstructing weekday) and ``reports/closure_free_slices.csv`` (one row per
candidate slice range).  Nothing here runs a backtest or changes settings.
"""

from __future__ import annotations

import argparse
import csv
from collections import Counter
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

DEFAULT_CLOSE = "17:00"
DEFAULT_BUFFER = 15
DEFAULT_TIMEZONE = "America/New_York"
CLOSE_WEEKDAYS = range(5)  # Monday..Friday, matching the profile contract


@dataclass(frozen=True)
class DayInfo:
    day: date
    bars: int
    first_minute: int | None
    last_minute: int | None
    kind: str


@dataclass(frozen=True)
class Slice:
    start: date
    end: date
    weekdays: int
    bars: int


def _clock_minutes(value: str) -> int:
    hour, minute = (int(part) for part in value.split(":"))
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        raise SystemExit(f"invalid clock {value!r}; use HH:MM")
    return hour * 60 + minute


def read_days(path: Path, timezone: str) -> dict[date, list[int]]:
    """Local minutes-of-day with data, grouped by local calendar date."""
    zone = ZoneInfo(timezone)
    days: dict[date, list[int]] = {}
    with path.open("r", encoding="utf-8", newline="") as handle:
        reader = csv.reader(handle)
        header = next(reader, None)
        if not header or not header[0].strip() == "timestamp":
            raise SystemExit(f"{path} does not look like a timestamp-first CSV feed")
        for row in reader:
            if not row or not row[0].strip():
                continue
            moment = datetime.fromisoformat(row[0].strip()).astimezone(zone)
            days.setdefault(moment.date(), []).append(moment.hour * 60 + moment.minute)
    if not days:
        raise SystemExit(f"{path} contains no bars")
    return days


def classify(day: date, minutes: list[int] | None, window_start: int, window_end: int) -> DayInfo:
    if not minutes:
        return DayInfo(day, 0, None, None, "no_data")
    first, last = min(minutes), max(minutes)
    if any(window_start <= minute < window_end for minute in minutes):
        kind = "normal"
    elif first >= 18 * 60:
        kind = "evening_only"
    elif last < window_start:
        kind = "early_close"
    elif last < window_end:
        kind = "data_ends_in_window"
    else:
        kind = "window_gap"
    return DayInfo(day, len(minutes), first, last, kind)


def clock(minute: int | None) -> str:
    return "" if minute is None else f"{minute // 60:02d}:{minute % 60:02d}"


def build(
    path: Path, close_clock: str, buffer_minutes: int, timezone: str
) -> tuple[list[DayInfo], list[DayInfo], list[Slice]]:
    close_minutes = _clock_minutes(close_clock)
    window_start = close_minutes - buffer_minutes
    if window_start < 0:
        raise SystemExit("the flat window would start before midnight; choose an earlier close time")
    days = read_days(path, timezone)
    first, last = min(days), max(days)

    infos: list[DayInfo] = []
    current = first
    while current <= last:
        minutes = days.get(current)
        if current.weekday() in CLOSE_WEEKDAYS:
            infos.append(classify(current, minutes, window_start, close_minutes))
        current += timedelta(days=1)

    risk = [info for info in infos if info.kind != "normal"]
    slices: list[Slice] = []
    previous: date | None = None
    for info in risk:
        start = first if previous is None else previous + timedelta(days=1)
        end = info.day - timedelta(days=1)
        if start <= end:
            slices.append(_slice_row(start, end, days))
        previous = info.day
    tail = previous + timedelta(days=1) if previous else first
    if tail <= last:
        slices.append(_slice_row(tail, last, days))
    return infos, risk, slices


def _slice_row(start: date, end: date, days: dict[date, list[int]]) -> Slice:
    weekdays = bars = 0
    current = start
    while current <= end:
        if current.weekday() in CLOSE_WEEKDAYS:
            weekdays += 1
            bars += len(days.get(current, ()))
        current += timedelta(days=1)
    return Slice(start, end, weekdays, bars)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--csv", default="XAUUSD_15m.csv", help="Bid/Ask M15 CSV feed")
    parser.add_argument("--close", default=DEFAULT_CLOSE, help="session close clock (HH:MM)")
    parser.add_argument("--buffer", type=int, default=DEFAULT_BUFFER, help="pre-close flat buffer in minutes")
    parser.add_argument("--timezone", default=DEFAULT_TIMEZONE, help="session IANA timezone")
    parser.add_argument("--out-dir", default="reports", help="where the CSV files are written")
    args = parser.parse_args(argv)

    path = Path(args.csv)
    infos, risk, slices = build(path, args.close, args.buffer, args.timezone)
    out = Path(args.out_dir)
    out.mkdir(parents=True, exist_ok=True)

    closures_path = out / "dataset_closures.csv"
    with closures_path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle, lineterminator="\n")
        writer.writerow(["date", "weekday", "kind", "bars", "first_bar_local", "last_bar_local"])
        for info in infos:
            writer.writerow([
                info.day.isoformat(),
                info.day.strftime("%a"),
                info.kind,
                info.bars,
                clock(info.first_minute),
                clock(info.last_minute),
            ])

    slices_path = out / "closure_free_slices.csv"
    with slices_path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle, lineterminator="\n")
        writer.writerow(["start", "end", "weekdays", "bars"])
        for item in slices:
            writer.writerow([item.start.isoformat(), item.end.isoformat(), item.weekdays, item.bars])

    kinds = Counter(info.kind for info in infos)
    lengths = sorted(item.weekdays for item in slices)
    print(f"feed            : {path}")
    print(f"session window  : {clock(_clock_minutes(args.close) - args.buffer)}-{args.close} {args.timezone}")
    print(f"weekdays checked: {len(infos)}")
    for kind, count in sorted(kinds.items()):
        print(f"  {kind:<20} {count}")
    print(f"obstructing days: {len(risk)}  -> {closures_path}")
    print(f"closure-free slices: {len(slices)}  -> {slices_path}")
    if lengths:
        median = lengths[len(lengths) // 2]
        print(f"  weekdays per slice: min {lengths[0]} / median {median} / max {lengths[-1]}")
        print(f"  slices >= 20 weekdays: {sum(1 for n in lengths if n >= 20)}")
        print(f"  slices >= 40 weekdays: {sum(1 for n in lengths if n >= 40)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
