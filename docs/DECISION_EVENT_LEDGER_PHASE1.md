# Decision & Event Ledger — Phase 1

**Status:** Implemented  
**Scope:** Per-run, append-only audit history for Web UI backtests. No strategy or execution-policy change.

## Purpose

The ledger records how a run progressed from published native line values through candidate evaluation, strategy decisions, order lifecycle, fills and closed trades. It is an audit output only. The Strategy never reads it, it does not reconstruct `BotState`, and it is separate from `state/oos_exposure.jsonl`.

Each Web UI run owns one file:

```text
web_runs/<RUN_ID>/events.jsonl
```

The Web UI run-detail view exposes this file through the **Event Ledger JSONL** download.

## Event envelope

Each line is one independent JSON object. The initial schema is `schema_version: 1`.

| Field | Meaning |
|---|---|
| `schema_version` | Event schema version |
| `run_id` | Owning Web UI run |
| `sequence` | Monotonic append sequence, starting at 1 |
| `event_id` | Deterministic `<run_id>:<sequence padded to 9 digits>` |
| `event_type` | Uppercase lifecycle/event name |
| `event_time_utc` | Domain event time; historical engine events use simulated UTC |
| `recorded_at_utc` | Wall-clock UTC time when the record was created |
| `event_time_basis` | `explicit_event_time` or `recorded_wall_clock` |
| `source_system` | `runner`, `data`, `line_generation`, `trading`, `execution` or `backtest` |
| `instrument` | Instrument, currently XAUUSD |
| `candle_id` | Relevant native-period or execution-candle identity, when applicable |
| `line_ids` | Exact Monthly/Weekly level IDs used by the event |
| `line_snapshot_ids` | Numeric Monthly and Weekly snapshot IDs consumed |
| `candidate_id` | Candidate identity, when applicable |
| `decision_id` | Strategy decision identity, when applicable |
| `order_id` | Order identity, when applicable |
| `fill_id` | Fill identity, when applicable |
| `trade_id` | Trade identity, when applicable |
| `payload` | Event-specific facts and source details |

`sequence` is the authoritative ordering field. In a historical replay, event time can move backward relative to wall-clock time: for example, `RUN_STARTED` is recorded now while the first simulated market event may be years earlier. `recorded_at_utc` and `event_time_basis` make those two clocks explicit.

## Correlation chain

The primary audit chain is:

```text
Line ID
  -> Candidate ID
  -> Decision ID
  -> Order ID
  -> Fill ID
  -> Trade ID
```

- A decision records the M15 candle that triggered it and both active numeric line-snapshot IDs.
- A candidate records the specific Monthly/Weekly line IDs and its eligibility result/blockers.
- An order intent and its placed order retain the candidate, decision and line lineage.
- A fill retains the order, candidate, decision, line and execution-candle identities, plus the resulting trade ID.
- A closed trade retains the same chain and the exit candle identity.

The IDs are audit references to the existing strategy/execution objects. They do not alter how a candidate is selected, how an order is priced, or how a fill is processed.

## Event types

The current implementation records these principal event groups:

**Run lifecycle**

- `RUN_QUEUED`
- `RUN_STARTED`
- `RUN_COMPLETED`
- `RUN_ABORTED`
- `RUN_FAILED`
- `RUN_ABANDONED`

**Data and line publication**

- `REPLAY_STARTED`
- `NATIVE_PERIOD_CANDLE_PUBLISHED`
- `NUMERIC_LINE_SNAPSHOT_PUBLISHED`
- `WARMUP_COMPLETED`
- `REPLAY_COMPLETED`

**Trading decisions**

- `STRATEGY_DECISION_CREATED`
- `CANDIDATE_EVALUATED`
- `ORDER_INTENT_CREATED`
- `ORDER_INTENT_NOT_PLACED`

**Execution lifecycle**

- `ORDER_PLACED`
- `ORDER_FILLED`
- `ORDER_CANCELLED`
- `ORDER_CANCEL_FAILED`
- `REFRESH_BLOCKED`
- `SESSION_FLATTENED`
- `EOD_NO_EXPOSURE`
- `EOD_QUOTE_UNAVAILABLE`
- `EOD_FLAT_INCOMPLETE`
- `TRADE_CLOSED`

The exact subset depends on what occurred in the run. Absence of an event means that transition did not occur or was not applicable; it must not be inferred as a successful action.

## Append-only and recovery guarantees

- A new ledger is created using exclusive file creation. An existing `events.jsonl` is never overwritten.
- Each event is serialized and validated before append; non-finite JSON numbers are rejected.
- Each record is written as one complete JSON line, flushed, and periodically `fsync`-ed. The terminal record is flushed and `fsync`-ed.
- Each run has its own file and monotonic sequence; there is no shared global event file.
- If a run is interrupted, startup recovery validates the existing prefix (schema, run ID, instrument, sequence and event ID) and appends `RUN_ABANDONED`. It never rewrites or truncates prior bytes.
- An incomplete final JSON line or invalid sequence is left untouched for forensic inspection; recovery does not repair it by deleting data.
- The ledger is an operational audit artifact, not the OOS exposure record. Tests and ledger writes do not append to `state/oos_exposure.jsonl`.

## Behavior isolation

`run_replay` accepts an optional event sink. When omitted, no ledger file is created and the normal in-memory/library Backtest interface is unchanged. When provided, events are emitted from the existing replay milestones. The event sink is never passed into `TradingSystem` and is never read by Strategy, Broker, BotState or Trade Analysis.

A paired integration test runs the same native-period synthetic trade once without a ledger and once with a ledger. It asserts the full `BacktestResult.to_dict()` is identical and verifies the Line → Candidate → Decision → Order → Fill → Trade links. This directly guards against event instrumentation changing trades, equity, metrics or the existing order audit.

Web UI runs create `events.jsonl` in their `web_runs/<RUN_ID>/` directory and include the filename, schema version, count, byte size and SHA-256 in `report.json`. The API download route serves it as NDJSON.

Direct CLI/library runs do not automatically create a `web_runs` directory; callers can explicitly provide an `EventLedgerWriter` as `event_sink` when they need a standalone ledger.

## Out of scope

- No chart renderer, chart image, screenshot or image interpretation.
- No Tick data ingestion or Tick execution.
- No automatic strategy feedback or parameter changes.
- No change to strategy rules, order planning, broker fills, session policy or accounting.
- No full-history P/L revalidation in this phase; validation focuses on event correctness and proving the optional sink does not change the Backtest result.
