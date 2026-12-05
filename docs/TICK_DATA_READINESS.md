# Tick-Data Readiness

## Current execution model

The execution feed is `data/XAUUSD_15m.csv`: M15 **Bid and Ask OHLC** with
UTC bar-open timestamps. It is used only for simulated entry/exit prices,
SL/TP and the New York session-close quote. It is never used to build strategy
reference levels. Monthly levels come only from `data/XAUUSD_1M.csv`; Weekly
levels come only from `data/XAUUSD_1W.csv`. `data/XAUUSD_4h.csv` remains on disk
but is inactive in the strategy/backtest pipeline.

M15 OHLC cannot prove the order in which intrabar prices moved. The engine
therefore keeps a **conservative** entry-candle policy:

- a TP touch inside the entry candle is not credited;
- if the SL is touched in the entry candle, the stop is assumed to have happened
  after the fill;
- if both brackets are touched in a later candle, the stop wins
  (`same_bar_policy: stop_first`).

This is a bar-level approximation, not tick reconstruction.

## What a future tick feed must provide

| Field | Requirement |
|---|---|
| `timestamp` | ISO-8601 instant with explicit UTC offset, millisecond precision or better |
| `bid` | positive decimal price |
| `ask` | positive decimal price, `ask >= bid` |
| `instrument` | symbol identifier, must match `XAUUSD` |
| `source` | feed/provider label |

The file must be in strict non-decreasing time order. Exact duplicate quotes,
conflicting quotes at the same instant, out-of-order rows and crossed quotes are
**reported**, never silently repaired or reordered.

## Validation

```powershell
python -m xauusd_bot.tick_data "path\to\ticks.csv" --max-gap 5
```

The command prints a JSON report (`VALID` / `INVALID`) with row counts,
duplicate/out-of-order/crossed-quote counts, instrument and source labels,
first/last timestamps, and gaps above the requested threshold. It never writes
data and never converts OHLC into ticks.

Library API: `xauusd_bot.tick_data.validate_tick_file`,
`validate_tick_rows`, `iter_tick_quotes`.

## Status

- **No tick data is included in this project.** Nothing was fabricated.
- M15 remains the execution feed only; native 1M/1W files are the sole
  reference-level sources.
- CSV/engine timestamps are UTC; user-facing date/time is Iran Standard Time
  (`Asia/Tehran`, UTC+03:30). The simulated market-session calendar targets
  New York (`America/New_York`) and is not broker-verified.
- Intrabar ordering remains **unresolved** and is reported separately from
  strategy results (`metrics.same_bar`).
- Completing a tick-level study does **not** require 21 years of tick data; a
  representative sample is enough to measure how often the conservative
  assumption changes an outcome.
- Switching the execution feed is an explicit, separate change: it is not
  enabled by validating a tick file.
