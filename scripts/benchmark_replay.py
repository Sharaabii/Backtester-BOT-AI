"""Measure replay runtime and peak traced memory for a date window.

    python scripts/benchmark_replay.py --start 2005-05-07 --end 2011-12-25

Prints JSON: elapsed seconds, peak traced memory, bars, trades.  Measurements
only; nothing in the engine changes because of this script.
"""

from __future__ import annotations

import argparse
import json
import time
import tracemalloc
from datetime import datetime
from pathlib import Path

from xauusd_bot.backtest import run_simulation
from xauusd_bot.config import load_settings
from xauusd_bot.streaming import CsvReplayFeed
from xauusd_bot.time_utils import parse_user_datetime
from xauusd_bot.webui.broker_profile import BrokerProfileStore, apply_broker_profile

PROJECT_ROOT = Path(__file__).resolve().parent.parent


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--csv", default=str(PROJECT_ROOT / "data" / "XAUUSD_15m.csv"))
    parser.add_argument("--start", required=True)
    parser.add_argument("--end", required=True)
    parser.add_argument("--tolerance", type=float, default=25.0)
    parser.add_argument("--stop-loss", type=float, default=6.0)
    parser.add_argument("--take-profit", type=float, default=6.0)
    parser.add_argument("--label", default="benchmark")
    args = parser.parse_args(argv)

    settings = load_settings(PROJECT_ROOT / "config" / "default.yaml")
    profile = BrokerProfileStore(
        PROJECT_ROOT / "state" / "broker_simulation_profile.json"
    ).load()
    settings = apply_broker_profile(settings, profile)
    settings = settings.with_overrides(confluence_tolerance_pips=args.tolerance)
    from dataclasses import replace

    settings = replace(
        settings,
        orders=replace(
            settings.orders,
            stop_loss_pips=round(args.stop_loss / 0.10, 6),
            take_profit_pips=round(args.take_profit / 0.10, 6),
        ),
    )

    tracemalloc.start()
    started = time.perf_counter()
    result = run_simulation(
        CsvReplayFeed(Path(args.csv)),
        settings,
        start=parse_user_datetime(args.start, settings.data.display_timezone),
        end=parse_user_datetime(
            args.end, settings.data.display_timezone, end_of_day=True
        ),
        label=args.label,
    )
    elapsed = time.perf_counter() - started
    _current, peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()

    print(
        json.dumps(
            {
                "start": args.start,
                "end": args.end,
                "elapsed_seconds": round(elapsed, 2),
                "peak_traced_mb": round(peak / (1024 * 1024), 2),
                "bars": result.bars,
                "trades": len(result.trades),
                "net_profit": result.metrics.get("net_profit"),
                "tolerance_pips": args.tolerance,
                "stop_loss_price": args.stop_loss,
                "take_profit_price": args.take_profit,
            },
            indent=2,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
