# Trading Bot V1 — Release Notes (2026-11-24)

## Current stage

This package is for historical simulation and controlled research only. It does
not connect to MT5 Demo or Live accounts. Live trading remains disabled.

## Implemented and verified

- Production CLI Backtest, Paper, Experiments and Web UI replay use the
  sequential `CsvReplayFeed` / `run_replay` path. Experiments create a fresh
  feed and fresh engine state for every evaluation.
- `BarOpenEvent` exposes only timestamp and Bid/Ask Open. Numeric High/Low/Close
  parsing and completed Candle construction occur only when the close event is
  requested.
- Monthly and Weekly levels are aggregated incrementally and published only
  after their periods complete. Future-suffix poisoning and prefix-invariance
  checks protect the causal replay contract.
- BUY confluence uses the highest eligible line plus $0.50; SELL uses the
  lowest eligible line minus $0.50. A confluence fill consumes both member
  lines' credits for the filled direction only.
- Same-cycle, same-zone, same-direction sibling pending orders are invalidated
  after a confirmed fill, using broker-confirmed cancellation and fail-fast
  handling. Confirmed fills and credits are preserved on abort.
- Entry-candle TP is not credited. If the adverse SL is touched in the entry
  candle, the simulator applies the conservative stop assumption. This is an
  M15 OHLC approximation, not tick reconstruction.
- A hypothetical Broker Simulation panel supports account balance, contract
  size, leverage display, session/overnight-flat schedule, fallback spread for
  single-price feeds, commission, slippage, directional swap and rollover
  assumptions. It never modifies `config/default.yaml` or enables Live mode.
- A per-run provenance fingerprint records dataset, source and effective
  settings hashes for new CLI/UI run artifacts where applicable.
- OOS exposure logging is append-only and warning-oriented; it does not lock or
  prevent research runs.
- Wheel package discovery includes the `webui` subpackage and static assets.
- CLI date-only `--end` values are inclusive through 23:59:59. Experiment
  tolerance inputs reject empty, duplicate, non-positive and non-finite values.

## Latest validation

- Full test suite: **462 passed, 0 failed, 0 skipped**.
- JavaScript syntax check: passed.
- Wheel build and isolated package-content check: passed; Web UI module and
  static assets are included.
- CLI config check: passed.
- Controlled CLI M15 streaming smoke test: completed and wrote an isolated
  report; no trades were generated in that short window.

## Hypothetical Broker Simulation defaults

The profile defaults are scenario assumptions, not verified broker terms:

- USD account; $10,000 initial balance.
- 100 oz per 1.00 lot (unverified).
- 1:100 leverage (informational only; no margin/stop-out engine).
- Daily flat 15 minutes before 17:00 `America/New_York` on weekdays; this
  session schedule is inferred from dataset gaps and is not broker-verified.
- Fallback spread $0.30 is for single-price data only. The primary Bid/Ask data
  already includes spread and must not be charged a second time.
- Commission, slippage and swap remain unmodelled while their fields are blank.

## Decisions / external inputs still required

1. The exact TradingView XAUUSD chart symbol and one observed weekly candle
   open are needed to verify the engine's ISO Monday 00:00 UTC boundary against
   TradingView's symbol/session calendar. The engine's current weekly boundary
   has not been changed.
2. January 2005 appears to contain all weekdays in the data, but its leading
   Monthly period remains conservatively excluded until an authoritative
   trading-session calendar confirms completeness. The first weekly bucket
   2004-W53 remains excluded as genuinely partial.
3. Actual account currency, contract size, volume rules, leverage/margin tiers,
   margin-call/stop-out, commission basis/minimum, slippage, BUY/SELL swap,
   triple-swap day, rollover and session schedule are required before the
   profile can be called broker-verified. Margin call and stop-out are not
   currently simulated.
4. Tick Bid/Ask data is required to resolve exact intrabar ordering. M15 OHLC
   cannot reveal whether a price level was touched before or after an entry.
5. `strategy.confluence_tolerance_pips` remains intentionally unset in the
   official YAML. Experimental tolerance values are per-run assumptions only.
6. Repeated inspection or parameter changes based on OOS results can still
   compromise independent evidence; the exposure log provides visibility, not
   a technical lock.

## Historical artifacts

Older reports, scenario files and Web UI runs are retained. See
`reports/README.md`; they may use legacy M5 data, manual Entry Reference /
Credit Ownership settings, or pre-conservative execution assumptions and must
not be treated as current-version performance evidence.
