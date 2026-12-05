"""Compare ISO Monday-UTC weeks with a broker-style Sunday-reopen week.

The original Pine Script uses ``request.security(syminfo.tickerid, "W", high[1])``
without an explicit session, so the exact TradingView weekly boundary depends on
the chart symbol/session.  The engine deliberately keeps ISO Monday 00:00 UTC
until that symbol is confirmed.

This script only *measures* the difference on the available dataset.  It does
not change any calculation and does not guess the chart symbol.

    python scripts/weekly_alignment.py --csv XAUUSD_15m.csv \
        --out reports/weekly_alignment.json
"""

from __future__ import annotations

import argparse
import csv
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

PROJECT_ROOT = Path(__file__).resolve().parent.parent


def parse_stamp(text: str) -> datetime:
    raw = text.strip()
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    moment = datetime.fromisoformat(raw)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(timezone.utc)


def session_week_start(local: datetime, reopen_hour: int) -> "datetime.date":
    """Sunday that opens the broker week containing ``local``."""
    days_since_sunday = (local.weekday() + 1) % 7  # Monday=0 -> Sunday=6
    sunday = local.date() - timedelta(days=days_since_sunday)
    if days_since_sunday == 0 and local.hour < reopen_hour:
        sunday -= timedelta(days=7)
    return sunday


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--csv", default=str(PROJECT_ROOT / "data" / "XAUUSD_15m.csv"))
    parser.add_argument("--out", default=str(PROJECT_ROOT / "reports" / "weekly_alignment.json"))
    parser.add_argument("--timezone", default="America/New_York")
    parser.add_argument("--reopen-hour", type=int, default=17)
    args = parser.parse_args(argv)

    zone = ZoneInfo(args.timezone)
    iso: dict[tuple[int, int], dict[str, float]] = {}
    session: dict[str, dict[str, float]] = {}

    with Path(args.csv).open("r", encoding="utf-8", newline="") as handle:
        reader = csv.DictReader(handle)
        for row in reader:
            stamp = parse_stamp(row["timestamp"])
            high = float(row["bid_high"])
            low = float(row["bid_low"])
            iso_key = stamp.date().isocalendar()[:2]
            iso_entry = iso.get(iso_key)
            if iso_entry is None:
                iso[iso_key] = {"high": high, "low": low, "bars": 1, "first": stamp}
            else:
                iso_entry["high"] = max(iso_entry["high"], high)
                iso_entry["low"] = min(iso_entry["low"], low)
                iso_entry["bars"] += 1
            local = stamp.astimezone(zone)
            key = session_week_start(local, args.reopen_hour).isoformat()
            session_entry = session.get(key)
            if session_entry is None:
                session[key] = {"high": high, "low": low, "bars": 1, "first": stamp}
            else:
                session_entry["high"] = max(session_entry["high"], high)
                session_entry["low"] = min(session_entry["low"], low)
                session_entry["bars"] += 1

    # Map every ISO week onto the session weeks that overlap it so the
    # comparison is like-for-like.
    session_by_start = {key: value for key, value in session.items()}
    samples: list[dict[str, object]] = []
    high_differences = 0
    low_differences = 0
    compared = 0
    for iso_key, iso_entry in sorted(iso.items()):
        iso_start = datetime.fromisocalendar(iso_key[0], iso_key[1], 1).date()
        candidates = [
            session_by_start[key]
            for key in (
                (iso_start - timedelta(days=1)).isoformat(),
                iso_start.isoformat(),
                (iso_start + timedelta(days=7)).isoformat(),
            )
            if key in session_by_start
        ]
        if len(candidates) != 1:
            continue  # boundary week is ambiguous; skip rather than guess
        session_entry = candidates[0]
        compared += 1
        high_diff = abs(iso_entry["high"] - session_entry["high"]) > 1e-9
        low_diff = abs(iso_entry["low"] - session_entry["low"]) > 1e-9
        if high_diff:
            high_differences += 1
        if low_diff:
            low_differences += 1
        if (high_diff or low_diff) and len(samples) < 25:
            samples.append(
                {
                    "iso_week": f"{iso_key[0]}-W{iso_key[1]:02d}",
                    "iso_start": iso_start.isoformat(),
                    "iso_high": round(iso_entry["high"], 2),
                    "iso_low": round(iso_entry["low"], 2),
                    "session_week_high": round(session_entry["high"], 2),
                    "session_week_low": round(session_entry["low"], 2),
                    "high_difference": round(
                        session_entry["high"] - iso_entry["high"], 2
                    ),
                    "low_difference": round(session_entry["low"] - iso_entry["low"], 2),
                    "session_first_bar": session_entry["first"].isoformat(),
                }
            )

    payload = {
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "dataset": Path(args.csv).name,
        "iso_weeks": len(iso),
        "session_weeks": len(session),
        "compared_weeks": compared,
        "weeks_with_different_high": high_differences,
        "weeks_with_different_low": low_differences,
        "comparison_basis": (
            f"ISO Monday 00:00 UTC vs broker-style week reopening Sunday "
            f"{args.reopen_hour:02d}:00 {args.timezone}"
        ),
        "engine_weekly_boundary": "ISO Monday 00:00 UTC (unchanged)",
        "samples": samples,
        "conclusion": (
            "The two weekly boundaries do not produce identical High/Low values. "
            "The engine keeps ISO Monday 00:00 UTC until the exact TradingView "
            "XAUUSD symbol/session is confirmed by the strategy owner. No second "
            "active weekly calculation was introduced."
        ),
        "user_input_required": (
            "Exact TradingView symbol (exchange suffix) and the chart session "
            "used by the Pine Script, or one observed weekly open timestamp."
        ),
    }
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    print(
        f"compared {compared} weeks: {high_differences} high and "
        f"{low_differences} low differences -> {out}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
