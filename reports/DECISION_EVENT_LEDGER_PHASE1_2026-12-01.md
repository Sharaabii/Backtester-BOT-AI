# Trading Bot V2 — Phase 1 Decision & Event Ledger Implementation Report

**Date:** 2026-12-01  
**Base:** `Trading-Bot-V1.5-modular-pipeline.zip`  
**Base SHA-256:** `9603f92ff5278739f83baf66edeba6a5739b945d708362b9c218c67aefc54a6d`  
**Result:** Implemented; automated validation passed.

## 1. Scope delivered

Implemented the first approved development phase: one append-only `events.jsonl` file per Web UI run under `web_runs/<RUN_ID>/`.

The ledger records:

- run creation/start/completion/abort/failure/interruption;
- completed native Monthly and Weekly candle publication;
- numeric Monthly and Weekly line snapshot publication;
- warm-up completion and replay completion;
- Strategy decisions and each Candidate evaluation (accepted or rejected);
- Order Intents and cases where an intent was not placed;
- order placement, fill, cancellation, cancellation failure and session/EOD events;
- closed-trade records.

The event envelope carries run ID, sequence, deterministic event ID, event type, source system, instrument, domain event time, wall-clock record time, event-time basis and optional candle/line/snapshot/candidate/decision/order/fill/trade IDs.

## 2. Important implementation details

### Append-only writer

Added `src/xauusd_bot/systems/event_ledger.py` with:

- exclusive-create behavior (`O_EXCL`); it refuses to overwrite an existing file;
- monotonic per-run sequence and deterministic event IDs;
- strict JSON serialization (`allow_nan=False`);
- per-record flush and periodic `fsync`, plus final `fsync`;
- one terminal marker per completed/aborted/failed/abandoned run;
- restart validation of schema, run ID, instrument, sequence and event ID;
- append-only resume for interrupted runs, without editing the existing prefix;
- re-entrant locking so concurrent emit/finish operations cannot duplicate the terminal event.

The timestamp model explicitly separates `event_time_utc` (simulation/domain time) from `recorded_at_utc` (wall-clock write time). `sequence` is the canonical ordering of ledger records.

### Correlation chain

The implementation makes the following chain directly queryable:

`Line ID → Candidate ID → Decision ID → Order ID → Fill ID → Trade ID`

Execution events inherit the candidate/decision/line lineage created at order placement. The fill event assigns both a stable fill identity and trade identity; the close event references the same IDs. Execution `candle_id` identifies the M15 candle on which the fill, cancellation or close occurred, while the decision event identifies the candle that triggered the decision.

### Web UI integration

- `BacktestRunner` creates a ledger for each newly created Web UI run and records `RUN_QUEUED` / `RUN_STARTED`.
- The replay receives the optional event sink through the existing engine adapter interface.
- Completed, aborted and failed jobs receive the matching terminal event.
- Startup recovery validates and appends `RUN_ABANDONED` to an interrupted run's ledger.
- `RunStore` allowlists `events.jsonl` for reading/export.
- The server exposes `/api/runs/<RUN_ID>/export/events.jsonl` as NDJSON.
- The run-detail UI includes an **Event Ledger JSONL** download link.
- `report.json` records ledger filename, schema version, event count, size, SHA-256 and append-only status.

CLI/library calls that do not provide an event sink retain their existing behavior and do not silently create a Web UI run folder.

## 3. Behavior isolation proof

Added a real replay integration test using native Monthly and Weekly source files and a synthetic M15 execution sequence that produces one filled and closed trade.

The same candle inputs and settings are run twice:

1. without an Event Ledger;
2. with an `EventLedgerWriter` supplied as the optional observer.

The test asserts complete equality of `BacktestResult.to_dict()` in both runs. Therefore the test directly compares trades, equity, metrics, evaluations, cycles, order events and analysis. It also checks event order and verifies that the same line IDs, snapshot IDs, candidate ID, decision ID, order ID, fill ID and trade ID are linked from decision through close.

The test suite additionally covers exclusive creation, sequence numbering, UTC normalization, distinct event/record clocks, non-finite payload rejection, resume without rewriting bytes, instrument/run mismatch rejection, runner success/failure/abort/recovery terminal records and the HTTP export route.

## 4. Validation results

| Check | Result |
|---|---:|
| Baseline full test suite | 549 passed |
| Phase 1 full test suite | **556 passed, 0 failed** |
| Focused Event Ledger / architecture / runner / API set | 93 passed |
| Restart recovery + Event Ledger + architecture regression subset | 14 passed |
| Python compileall | Passed |
| JavaScript `node --check` | Passed |
| Wheel build | Passed |
| Clean `--target` wheel installation/import | Passed; 9 target modules imported |

The clean wheel import check covered all eight `xauusd_bot.systems` modules, including `event_ledger`, plus the Web UI package.

## 5. Protected-state verification

Working copy compared against the pristine extracted Modular Pipeline baseline:

- `config/default.yaml`: byte-identical;
- Monthly, Weekly, M15 and 4H CSV files: byte-identical;
- Strategy, Confluence, Eligibility, Orders, Broker, State, Levels, Metrics, Risk, Session Calendar and Streaming modules: byte-identical;
- operational `state/oos_exposure.jsonl`: byte-identical, 55,217 bytes, SHA-256 `907d1a1c5c87f48de6ae4aaa2b542fcd4ff1bf5b5cc1f65e32c2999021f3bb6d`;
- no prior run reports or historical Web UI runs were rewritten.

No strategy rule, order rule, execution policy, broker assumption, dataset, official configuration or OOS exposure record was intentionally changed.

Files added in this phase:

- `src/xauusd_bot/systems/event_ledger.py`
- `tests/test_event_ledger.py`
- `docs/DECISION_EVENT_LEDGER_PHASE1.md`
- `reports/DECISION_EVENT_LEDGER_PHASE1_2026-12-01.md`

Existing files changed are listed in the delivery Manifest. No files were removed.

## 6. Limitations and next phase

- The ledger is created automatically for Web UI runs. A plain CLI/library run must explicitly supply an event sink if it needs a ledger artifact.
- No full 14.88-year or 536,067-candle backtest was rerun for this observational instrumentation phase. The no-ledger/with-ledger end-to-end replay test proves identical results for a real simulated trade fixture, but it does not replace a later full-run operational soak test.
- Event persistence is intentionally part of the run's audit contract. A write failure is surfaced rather than silently dropping events.
- Tick Data, Tick Execution, advanced MAE/MFE, and AI Trade Reviewer remain future phases.

The operational OOS log remains separate from `events.jsonl`; it is not used as a general event store.
