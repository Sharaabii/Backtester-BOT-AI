"""Historical data quality analysis.

The report states what the file *is* and what it cannot support. Missing-bar
counts use an explicit assumption (a continuous 24x5 market) because the actual
broker session calendar is not established; the assumption is reported, never
presented as fact.
"""

from __future__ import annotations

from collections import Counter
from datetime import datetime, timedelta
from statistics import median
from typing import Sequence

from .market_data import BidAskCandle, Candle, MarketDataError

TIMEFRAME_SECONDS = {
    "M1": 60,
    "M5": 300,
    "M15": 900,
    "M30": 1800,
    "H1": 3600,
    "H4": 14400,
    "D1": 86400,
}


def infer_timeframe(candles: Sequence[Candle]) -> str:
    """Infer the nominal timeframe from the median timestamp delta."""
    if len(candles) < 3:
        return "UNKNOWN"
    deltas = [
        (candles[index + 1].open_time - candles[index].open_time).total_seconds()
        for index in range(len(candles) - 1)
    ]
    step = median(deltas)
    for name, seconds in TIMEFRAME_SECONDS.items():
        if abs(step - seconds) <= max(1.0, seconds * 0.01):
            return name
    return f"{int(step)}s"


def _is_weekend(when: datetime) -> bool:
    # Saturday, or Sunday before the nominal 22:00 open.
    return when.weekday() == 5 or (when.weekday() == 6 and when.hour < 22)


def _valid_ohlc(candle: Candle) -> bool:
    if min(candle.open, candle.high, candle.low, candle.close) <= 0:
        return False
    if candle.high < candle.low:
        return False
    if candle.high < max(candle.open, candle.close):
        return False
    if candle.low > min(candle.open, candle.close):
        return False
    return True


def analyse(
    candles: Sequence[Candle],
    *,
    source: str,
    instrument: str = "XAUUSD",
    timeframe: str | None = None,
    price_series: str = "unspecified",
) -> dict[str, object]:
    if not candles:
        raise MarketDataError("no candles to analyse")

    ordered = sorted(candles, key=lambda candle: candle.open_time)
    times = [candle.open_time for candle in ordered]
    duplicates = Counter(times)
    duplicate_count = sum(count - 1 for count in duplicates.values() if count > 1)

    invalid = [candle for candle in ordered if not _valid_ohlc(candle)]
    zero_range = sum(1 for candle in ordered if candle.high == candle.low)
    weekend_bars = sum(1 for when in times if _is_weekend(when))
    non_monotonic = sum(
        1 for index in range(len(times) - 1) if times[index + 1] <= times[index]
    )

    deltas = [
        (times[index + 1] - times[index]) for index in range(len(times) - 1)
    ]
    step_seconds = median([delta.total_seconds() for delta in deltas]) if deltas else 0.0
    step = timedelta(seconds=step_seconds)

    gaps = [delta for delta in deltas if delta > step + timedelta(seconds=1)]
    missing_bars = (
        sum(int(delta.total_seconds() // step_seconds) - 1 for delta in gaps)
        if step_seconds
        else 0
    )
    largest = sorted(gaps, reverse=True)[:20]

    # Expected bars under a continuous 24x5 assumption (Sunday 22:00 to
    # Friday 22:00), from the first to the last timestamp.
    expected = 0
    if step_seconds:
        cursor = times[0]
        while cursor <= times[-1]:
            if not _is_weekend(cursor):
                expected += 1
            cursor += step
    coverage = (len(ordered) / expected * 100.0) if expected else None

    weekday_counts = Counter(when.strftime("%A") for when in times)
    prices = [candle.close for candle in ordered]
    closes = [candle.close for candle in ordered]

    _is_bidask = any(isinstance(c, BidAskCandle) for c in ordered)
    if _is_bidask:
        bids = [c.bid_close for c in ordered]
        asks = [c.ask_close for c in ordered]
        spreads = [c.spread_close for c in ordered]
        sorted_spreads = sorted(spreads)
        n = len(sorted_spreads)
        def _pct(x):
            return sorted_spreads[max(0, n * x // 100)]
        price_series = (
            "bid+ask (historical, spread recorded in spread_close)"
        )
        spread_available = True
        extra_price_range = {
            "min_bid_close": round(min(bids), 4),
            "max_bid_close": round(max(bids), 4),
            "min_ask_close": round(min(asks), 4),
            "max_ask_close": round(max(asks), 4),
            "min_spread_close": round(min(spreads), 4),
            "max_spread_close": round(max(spreads), 4),
            "median_spread_close": round(_pct(50), 4),
            "mean_spread_close": round(sum(spreads) / n, 4),
        }
    else:
        spread_available = False
        extra_price_range = {}
    return {
        "source": source,
        "instrument": instrument,
        "timeframe": timeframe or infer_timeframe(ordered),
        "price_series": price_series,
        "first_timestamp": times[0].isoformat(sep=" "),
        "last_timestamp": times[-1].isoformat(sep=" "),
        "total_candles": len(ordered),
        "duration_days": (times[-1] - times[0]).total_seconds() / 86400.0,
        "duplicate_timestamps": duplicate_count,
        "duplicate_examples": [
            when.isoformat(sep=" ")
            for when, count in duplicates.items()
            if count > 1
        ][:10],
        "non_monotonic_pairs": non_monotonic,
        "invalid_ohlc_records": len(invalid),
        "invalid_examples": [candle.to_dict() for candle in invalid[:10]],
        "zero_range_candles": zero_range,
        "weekend_candles": weekend_bars,
        "weekday_counts": dict(sorted(weekday_counts.items())),
        "nominal_step_seconds": step_seconds,
        "gap_count": len(gaps),
        "missing_bars_estimate": missing_bars,
        "coverage_percent_24x5": None if coverage is None else round(coverage, 3),
        "largest_gaps": [
            {
                "from": (times[index]).isoformat(sep=" "),
                "to": (times[index] + delta).isoformat(sep=" "),
                "duration_hours": round(delta.total_seconds() / 3600.0, 3),
                "missing_bars": int(delta.total_seconds() // step_seconds) - 1
                if step_seconds
                else None,
            }
            for index, delta in _largest_with_index(times, deltas, largest)
        ],
        "price_range": {
            "min_close": round(min(closes), 4),
            "max_close": round(max(closes), 4),
            "min_low": round(min(candle.low for candle in ordered), 4),
            "max_high": round(max(candle.high for candle in ordered), 4),
            **extra_price_range,
        },
        "timestamp_convention": (
            "timestamps are timezone-aware UTC (e.g. +00:00) and are "
            "normalised to naive UTC by the data reader; wall-clock times are "
            "therefore UTC."
        ),
        "spread_information_available": spread_available,
        "notes": (
            [
                "The file contains one price series only. Its quote side (bid, "
                "ask or last) is not recorded in the file; the engine therefore "
                "reconstructs the other side from a configured spread.",
                "No tick or M1 data is available here, so same-bar intrabar "
                "sequencing cannot be resolved from the data itself; the backtest "
                "uses the documented 'stop_first' conservative rule and counts "
                "every ambiguous bar.",
                "Missing-bar counts assume a continuous 24x5 market and are an "
                "estimate, not a broker session audit.",
            ]
            if not _is_bidask
            else [
                "The file contains both BID and ASK OHLC plus a recorded closing "
                "spread (spread_close = ask_close - bid_close at the candle "
                "close). The broker uses the real ask for BUY-limit fills and the "
                "real bid for SELL-limit fills, and the real bid for long exits "
                "and the real ask for short exits, so the spread is embedded in "
                "execution prices and is NOT charged as a separate fixed spread "
                "cost when real bid/ask data is used.",
                "Configured costs.spread_price is therefore ignored for "
                "execution/cost accounting on this feed; it remains in "
                "configuration as a documented legacy assumption for any "
                "single-price series that may still be used.",
                "No tick data is available here, so the exact intrabar path "
                "within a candle is not recorded; same-bar intrabar sequencing is "
                "resolved against the candle's bid/ask high/low, which is far more "
                "faithful than a reconstructed spread but is still bar-level, not "
                "tick-level.",
                "Missing-bar counts assume a continuous 24x5 market (Sunday 22:00 "
                "to Friday 22:00) and are an estimate, not a broker session audit.",
            ]
        ),
        "_prices": prices,
    }

def _largest_with_index(times, deltas, largest):
    """Pair each largest gap with its start index (stable, duplicated-safe)."""
    remaining = list(largest)
    out = []
    for index, delta in enumerate(deltas):
        if remaining and delta == remaining[0]:
            out.append((index, delta))
            remaining.pop(0)
        if not remaining:
            break
    return out


def strip_private(report: dict[str, object]) -> dict[str, object]:
    return {key: value for key, value in report.items() if not key.startswith("_")}
