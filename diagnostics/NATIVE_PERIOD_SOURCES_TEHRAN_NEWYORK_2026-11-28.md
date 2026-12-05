# Native Monthly/Weekly Sources and Timezone Separation — 2026-11-28

## Scope

Implemented in the working copy of Trading-Bot-V1.5. The uploaded source ZIP was not overwritten.

- Monthly reference levels are sourced only from `data/XAUUSD_1M.csv`.
- Weekly reference levels are sourced only from `data/XAUUSD_1W.csv`.
- `data/XAUUSD_15m.csv` remains available as the intraday execution feed for bid/ask fills, SL/TP, and session-close quote handling. It is not aggregated to produce Monthly or Weekly levels.
- `data/XAUUSD_4h.csv` remains on disk but is not referenced by the active level or execution pipeline.
- Legacy M15-to-period aggregation is disabled by the shipped `config/default.yaml`. Missing/invalid native Monthly or Weekly sources cause a fail-closed error rather than silently reverting to M15 aggregation.

## Level construction and causality

The existing nine-level formula is unchanged:

`step = (High - Low) / 8`

`Level[i] = Low + i * step`, for `i = 0..8`.

Levels use the BID OHLC values from the native timeframe files, matching the prior reference-line price side. Native source candles are validated for exact Bid/Ask column shape, OHLC consistency, strict timestamp order, duplicate timestamps, UTC period-boundary alignment, and contiguous calendar periods.

A period's LevelSet is published only when `period_end <= replay_time`. An M15 execution candle passed into the native level-feed interface is explicitly ignored for level construction. Hashes and row counts for both native source files are recorded in run provenance.

## Timezone policy

- Human-input dates/times, CLI display, Web UI display, and human-readable reports: `Asia/Tehran` (Iran Standard Time, UTC+03:30).
- Source CSV timestamps and internal replay clock: UTC.
- Simulated market-session calendar and rollover target: `America/New_York`, including New York daylight-saving transitions via IANA `zoneinfo`.
- The New York broker schedule remains explicitly hypothetical and is **not verified against a real broker**. This implementation does not claim that a real XAUUSD broker closes at 17:00 New York time.

## Verified CLI example

Command:

`python -m xauusd_bot.main levels --as-of '2026-11-28T22:51:00'`

The input is interpreted as Tehran local time. Output identifies:

- As-of: `2026-11-28 22:51:00 +0330 (Asia/Tehran)`
- Current published Monthly candle: `2026-10` (the November monthly candle was not complete)
- Current published Weekly candle: `2026-W47` (the W48 weekly candle was not complete)

The CLI output values were:

- Monthly 2026-10: Low `3869.98`, High `4225.89`, step `44.4878`.
- Weekly 2026-W47: Low `3502.69`, High `3900.25`, step `49.6952`.

## Tests and checks

- Full Python test suite: **543 passed, 0 failed** (`11.20s` in the recorded run; a final repeat completed in `10.97s`).
- JavaScript syntax check: `node --check src/xauusd_bot/webui/static/app.js` — passed.
- `config-check` — passed; confirms native sources, `legacy_period_aggregation_enabled=false`, `display_timezone=Asia/Tehran`, and M15 execution-only role.
- The CLI `levels` command was run against the actual 1M/1W files using the supplied Tehran timestamp above.
- Integration smoke replay: **30,000 M15 execution bars**, completed in `2.406s`, 25 trades. The smoke artifact `diagnostics/native_period_source_smoke_2026-11-28.json` records `source_mode=native_timeframe_files`, `execution_candles_used_for_levels=0`, and `execution_candles_ignored=30000`.
- The 30,000-bar smoke result is an integration check only, not a strategy-performance validation.
- A new full 536,067-bar historical replay did **not** complete within the available execution window. No new full-history profitability or performance result is claimed.

## Dataset integrity

SHA-256 values were independently computed from both the uploaded ZIP entries and the working-copy files. All four source datasets match byte-for-byte:

| File | SHA-256 |
|---|---|
| `data/XAUUSD_15m.csv` | `746e5cf2a649a5c4acd11928dc5a65cf715d04510d2f7f2fe35f16469730e649` |
| `data/XAUUSD_4h.csv` | `80386546aacc15c204bb471c7a1325771ca771be14261f870024d44df1c63865` |
| `data/XAUUSD_1M.csv` | `acc3f4f956336c927beffd03a49326499ee9aa60ca1f655c7f5898d060bd3e67` |
| `data/XAUUSD_1W.csv` | `78034c94a5e8e319c92602a792e53698e92ad80dd931a580f45702233e8b840c` |

## Remaining limitations

1. M15 is out of the **level-generation** path, but it remains the execution feed. Removing it from the execution engine too would require an alternative intraday price/tick source; otherwise realistic historical fills and SL/TP could not be simulated.
2. H4 is retained as a file but unused in the active pipeline.
3. Native W1 candles are aligned to Monday 00:00 UTC. Exact alignment with the user's TradingView broker symbol/session remains unverified until the exact TradingView XAUUSD symbol and its weekly candle open/session are confirmed.
4. The hypothetical New York session/holiday calendar is not a verified broker schedule. Its use must not be interpreted as confirmation of actual broker market hours.
5. Commission, slippage, swap, and margin-call/stop-out modeling limitations remain unchanged.
6. The existing official confluence tolerance remains unset in `config/default.yaml`; any run-level tolerance is still an explicit experimental override.

## Original archive

The uploaded `/mnt/data/Trading-Bot-V1.5.zip` was left unchanged. This report describes the separately packaged updated working copy.

## Test isolation for the append-only OOS ledger

During development, the CLI abort-path tests initially wrote synthetic `cli-backtest` / `manual_range_overlap` entries to `state/oos_exposure.jsonl`. The appended tail was inspected against the uploaded ZIP baseline: 42 added records, all generated by the test CLI paths, with no different source/category. Only that test-generated tail was removed by restoring the exact original file bytes from the uploaded ZIP; the original 68 records were preserved byte-for-byte.

The CLI abort/report tests were then isolated by replacing the OOS recorder in those unit tests with a no-op. The production append-only OOS recorder and runtime behavior were not changed.

A complete test run after this fix produced:

- `543 passed in 11.90s`
- OOS ledger before: 55,217 bytes; SHA-256 `907d1a1c5c87f48de6ae4aaa2b542fcd4ff1bf5b5cc1f65e32c2999021f3bb6d`
- OOS ledger after: 55,217 bytes; SHA-256 `907d1a1c5c87f48de6ae4aaa2b542fcd4ff1bf5b5cc1f65e32c2999021f3bb6d`
- No operational OOS ledger mutation during the final full test run.
