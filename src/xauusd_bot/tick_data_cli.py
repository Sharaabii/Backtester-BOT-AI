"""Validate tick-feed readiness from the command line.

    python -m xauusd_bot.tick_data path/to/ticks.csv [--max-gap 5]

Prints a JSON report.  A missing file or an invalid schema is reported, never
repaired: no tick data is generated from OHLC.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from .tick_data import validate_tick_file


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("path")
    parser.add_argument("--instrument", default="XAUUSD")
    parser.add_argument("--max-gap", type=float, default=None)
    args = parser.parse_args(argv)
    path = Path(args.path)
    if not path.is_file():
        print(json.dumps({"verdict": "INVALID", "errors": [f"file not found: {path}"]}, indent=2))
        return 2
    report = validate_tick_file(
        path, instrument=args.instrument, max_gap_seconds=args.max_gap
    )
    print(json.dumps(report.to_dict(), indent=2))
    return 0 if report.ok else 1


if __name__ == "__main__":
    sys.exit(main())
