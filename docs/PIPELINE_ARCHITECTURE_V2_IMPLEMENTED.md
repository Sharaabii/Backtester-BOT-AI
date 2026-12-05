# Trading Bot V1.5 — Modular Pipeline Architecture

**Status:** Implemented as a modular monolith  
**Scope:** Architecture and reporting boundaries only; no approved trading rule or execution-policy change  
**Line representation:** Numeric values only. Chart rendering and image-based interpretation are out of scope.

## 1. Runtime architecture

The project now composes five systems in one Python process:

```text
CandleDataSystem
      | BarOpenEvent / CompletedCandleEvent
      v
NumericLineGenerationSystem <--- native XAUUSD_1M.csv / XAUUSD_1W.csv
      | LineBook (numeric prices + stable IDs + source provenance)
      v
TradingSystem
      | StrategyDecision / OrderIntent
      v
ExecutionSystem
      | fills / exits / closed trade records
      v
TradeAnalysisSystem
      | descriptive TradeAnalysisReport
      v
CLI / Web UI / report.json
```

`TradingRuntime` is the composition root. `backtest.run_replay` remains the chronological orchestrator because it owns the three time phases and the state transitions. The systems are not separate processes or network services; they are independent Python boundaries inside a modular monolith.

## 2. System responsibilities

### 2.1 Candle data system

File: `src/xauusd_bot/systems/data.py`

`CandleDataSystem` wraps the existing `ReplayFeed` protocol and exposes its chronological events. The current production input is an existing M15 OHLC or Bid/Ask candle CSV. It publishes:

- `BarOpenEvent`: only timestamp and opening quote values are available.
- `CompletedCandleEvent`: the full candle becomes available only after its interval has completed.

The system does not pre-load future candles for strategy decisions. It does not currently build candles from raw Tick/quote data because no raw Tick source is part of this project archive; a future raw-data provider can implement the same event contract.

### 2.2 Numeric line generation system

Files:

- `src/xauusd_bot/systems/levels.py`
- `src/xauusd_bot/systems/contracts.py`
- candle acquisition/publication: `src/xauusd_bot/period_sources.py`

The Line System does not open or parse CSV files. It consumes `CompletedPeriodCandle` events emitted by the Data System and runs the existing `compute_levels()` formula:

- Monthly levels are computed only from candles delivered from `data/XAUUSD_1M.csv`.
- Weekly levels are computed only from candles delivered from `data/XAUUSD_1W.csv`.
- M15 completed candles are ignored by the line calculation.
- 4H remains stored but is not connected to the active pipeline.

Each completed source period produces a `NumericLineSnapshot` containing the source OHLC numbers, nine numeric line prices, stable line IDs, source-file SHA-256, source period, publication time and deterministic snapshot ID. The snapshot is a numeric data contract, not an image or chart object. There is no chart renderer in this implementation.

`LineBook` exposes the current Monthly and Weekly numeric snapshots to the trading system. The existing `LevelSet` price objects remain the input consumed by the proven strategy calculations. The numeric snapshot IDs are also attached to the strategy-decision audit so the exact line publications used by that decision can be traced later.

Publication still obeys `period_end <= replay_time`; future or forming Monthly/Weekly candles are not exposed early.

### 2.3 Trading decision system

File: `src/xauusd_bot/systems/trading.py`

`TradingSystem` receives a `LineBook`, replay time, BotState and numeric market reference price. It delegates to the existing pure `Strategy` engine and returns `StrategyDecision`:

- the unchanged `CycleResult`;
- IDs of the Monthly and Weekly numeric line snapshots consumed;
- the numeric `OrderIntent` records derived from the existing order plan.

It has no broker reference, no data-feed reference and no chart/image input. It does not execute orders.

### 2.4 Execution system

File: `src/xauusd_bot/systems/execution.py`

`ExecutionSystem` is the broker adapter boundary. The current replay composition injects `PaperBroker`; operations are delegated to that existing broker implementation so Bid/Ask execution, pending-order behavior, cancellation confirmation, entry-candle policy, EOD and accounting behavior remain in the established code. The adapter can later be replaced or extended without injecting broker methods into the trading decision system.

The existence of this boundary does not mean MT5 Live is ready. Existing MT5 limitations and live safety gates remain unchanged.

### 2.5 Post-execution trade analysis system

File: `src/xauusd_bot/systems/analysis.py`

`TradeAnalysisSystem` is called after a successful replay and receives closed-trade records plus the execution event log. It currently produces:

- overall trade totals and group statistics;
- breakdown by BUY/SELL;
- breakdown by setup kind;
- breakdown by exit reason;
- breakdown by Monthly and Weekly reference line;
- breakdown by exit hour and weekday in the configured display timezone;
- average, median, minimum and maximum holding duration;
- execution-flow counts (placed, filled, cancelled, closed and session events);
- data-quality flags (ambiguous execution, entry-candle exit, missing reference price/cycle ID).

The report is descriptive. `strategy_feedback_enabled` is always false. Analysis has no API to change strategy settings, order intents, BotState or broker behavior. Any later strategy proposal must go through the separate research/validation process and explicit approval.

The analysis is included in `BacktestResult.to_dict()` as `trade_analysis`, displayed in CLI output and exposed in the Web UI run-detail report. It is also available in the exported `report.json`.

## 3. Contracts between systems

| Producer | Contract | Consumer |
|---|---|---|
| Candle data | `BarOpenEvent`, `CompletedCandleEvent` | Replay orchestrator / execution |
| Line generation | `LineBook`, `NumericLineSnapshot`, `NumericLine` | Trading decision system |
| Trading | `StrategyDecision`, `OrderIntent` (`PendingOrder`) | Replay orchestrator / execution |
| Execution | `Fill`, `ClosedTrade`, order events | Replay orchestrator / analysis |
| Analysis | `TradeAnalysisReport` | CLI, Web UI and report export |

No screenshot, chart pixels or rendered line geometry is passed to the strategy. All trading levels are ordinary numeric prices and stable IDs.

## 3.1 Decision & Event Ledger (Phase 1)

Each Web UI run owns an ``events.jsonl`` file in ``web_runs/<run_id>/``. The
ledger is created exclusively for that run and appended to; an existing file is
never overwritten. Each record contains a schema version, run ID, monotonic
sequence, deterministic event ID, event type, source system, instrument,
``event_time_utc``, ``recorded_at_utc`` and ``event_time_basis``. Optional
correlation fields include candle ID, numeric line IDs, Monthly/Weekly snapshot
IDs, candidate ID, decision ID, order ID, fill ID and trade ID. Event payloads
contain the facts needed to audit the transition.

The principal chain is:

``Line ID -> Candidate ID -> Decision ID -> Order ID -> Fill ID -> Trade ID``

Decision and candidate events identify the M15 candle that triggered the
decision and the exact native line IDs/snapshot IDs it used. Execution events
retain that lineage while recording the candle on which the fill, cancellation
or close occurred. Each run ends with one terminal ``RUN_COMPLETED``,
``RUN_ABORTED``, ``RUN_FAILED`` or ``RUN_ABANDONED`` event. Interrupted runs
retain their existing prefix; recovery validates the file and appends the
terminal abandonment record without rewriting previous bytes.

``sequence`` is the authoritative event order. In historical replay,
``event_time_utc`` is simulated market time for engine events, while
``recorded_at_utc`` is the actual wall-clock write time; these can differ by
years. The two clocks are deliberately explicit.

The Event Ledger is separate from ``state/oos_exposure.jsonl``. It is an audit
output only: the Strategy never reads it, it cannot change decisions, and the
Trade Analysis System remains read-only. The Web UI exposes it as an NDJSON
artifact download. CLI/library runs that do not supply a per-run Web UI writer
retain their previous behavior and do not implicitly create a Web UI run folder.

## 3.2 Advanced Trade Analysis (Phase 2)

Implementation: ``src/xauusd_bot/systems/advanced_analysis.py`` and
``src/xauusd_bot/systems/analysis_cli.py``.

Every completed or aborted Web UI run attempts to create a separate
``trade_analysis.json`` artifact. This does not replace the existing compact
``TradeAnalysisReport`` or the original trade/equity files. The advanced report
is descriptive and read-only; ``strategy_feedback_enabled`` is always false.

The report contains:

- a decision funnel: decisions, candidates, eligible/rejected counts,
  candidate kind, intents, placements, fills, cancellations and closed trades;
- rule validity codes (`rule_validity_counts`, `rule_validity_by_eligibility`)
  kept separate from rejected-candidate causes (`rejections.cause_counts`, with
  `blocker_counts` as the blockers-only view), decision-level blocked reasons,
  missing settings, order-not-placed reasons, order rejections and reconciliation
  of the candidate event count against decision payload totals;
- Monthly and Weekly line analysis kept separate, with candidate exposure joined
  by the candidate's own `monthly`/`weekly` line ID and realized closed-trade
  performance joined by the timeframe-specific line ID. Legacy payloads without
  those fields are attributed only from published `line_ids` timeframes, and any
  candidate that cannot be attributed is listed rather than guessed or dropped;
- per-trade lineage from Decision -> Candidate -> Order Intent -> Order Placed
  -> Fill -> Trade Closed, including missing stages and coverage rate;
- trade-quality flags and breakdowns by side, setup, exit reason, Monthly line,
  Weekly line, exit hour and exit weekday. Time buckets use the configured display timezone;
- MAE/MFE per trade and by setup/side when the source execution CSV is available,
  its hash matches run provenance, and its M15 cadence can be verified.

MAE/MFE are price-distance estimates, not account-currency P/L. For BUY, the
analysis uses Bid High/Low; for SELL it uses Ask High/Low. Both quote sides are
required: a single-price OHLC file, or a Bid/Ask header missing either side, is
reported as ``SOURCE_LACKS_BID_ASK`` with null measurements instead of being
approximated from generic OHLC. Only complete M15 candles fully contained
between entry and exit are included. Partial entry/exit candles are excluded, including the bar whose
open timestamp equals the engine's recorded entry time. Rows with no complete
candle report null MAE/MFE, not zero. A provenance SHA-256 is required; absent
or mismatched hashes prevent the excursion calculation. These estimates cannot establish tick order,
queue position, latency, or real broker fills. Missing or mismatched source
hashes prevent the excursion calculation rather than silently using another
dataset.

The Web UI run detail exposes the artifact as **Advanced Trade Analysis** and
the API allowlist provides ``/api/runs/{id}/export/trade_analysis.json``. Stored
runs can also be re-analyzed offline without changing the source run:

``xauusd-analyze-run web_runs/<RUN_ID> --output reports/<RUN_ID>_trade_analysis.json``

The CLI refuses to overwrite an existing output path. Invalid/incomplete ledgers
remain visible in the report's integrity section and produce exit status ``3``;
a failed provenance-backed source verification produces ``4``, an unexpected or
contained analysis error ``5``, and invalid arguments or an existing output file
``2``. The analyzer does not repair or rewrite the ledger.

The analysis artifact has its own outcome, reported separately from the run
status: ``COMPLETED``, ``DEGRADED`` (partial, unmeasurable or unverified),
``INVALID`` (the Event Ledger is not trustworthy), ``UNAVAILABLE`` (no artifact)
or ``FAILED`` (generation/storage error). The run detail shows this badge and any
warnings, and the export route serves ``trade_analysis.json`` only when the run
registered it.

``DEGRADED`` includes an ``UNVERIFIED`` excursion verification. The analyzer
separates four facts that used to collapse into one: the execution file's
SHA-256 (file identity), the M15 grid verdict (``m15_spacing.status``), the
observed trade-lifetime coverage (per-trade ``temporal_coverage_status`` and the
aggregate ``temporal_coverage.status``) and the resulting
``verification_outcome``. ``VERIFIED`` needs all three of the hash, a verifiable
M15 grid and complete observed coverage; it is never granted by the hash alone or
by a single adjacent 15-minute pair. Expected market availability stays
``UNKNOWN`` because no authoritative broker or session calendar is available, so
an interval longer than 15 minutes is reported as an unobserved interval and
never as a missing candle. An ``UNVERIFIED`` result keeps the MAE/MFE values it
could measure and exits ``0``, printing the limitation to stderr.

## 4. Temporal and causality guarantees

The chronological replay remains:

1. At M15 bar open, the Data System publishes any native Monthly/Weekly candles whose period has closed by the current time.
2. The Line System receives those completed candles and calculates numeric LevelSets and NumericLineSnapshots.
3. If the published Monthly/Weekly cycle changed, send the numeric LineBook to TradingSystem.
4. TradingSystem evaluates only the published closed-period numeric lines and current M15 open price.
5. ExecutionSystem handles the already-active orders during the completed M15 interval.
6. After the interval closes, fills/exits are recorded. The M15 candle may be passed to the Line System's protocol guard, which deliberately ignores it.
7. After the run, TradeAnalysisSystem reads the completed trade/event records and builds a report.

The post-execution analyzer does not run inside the decision path and cannot feed future outcome information back into earlier decisions.

## 5. Compatibility and non-goals

- The explicit legacy M15 aggregation adapter remains available only for legacy in-memory tests/library callers that opt into it. The shipped project config keeps it disabled.
- `NativePeriodLevelFeed` remains as a backwards-compatible combined helper for direct legacy callers/tests. The active replay, `levels`/`candidates` CLI commands and `native_levels_as_of()` convenience selector use the split Data System -> Line System flow.
- The Monthly/Weekly formula, First-Touch selection, credit ownership, order offsets, pending/open limits, SL/TP, fill policy, session calendar and timezone configuration were not intentionally changed by this architecture work.
- No chart renderer or visual line inspector was added; this was explicitly deferred.
- No raw Tick-to-candle builder was added because the archive contains no Tick dataset/provider to define or validate that contract against.
- No autonomous AI/ML strategy reviewer was added. The new Analyzer is deterministic and descriptive only.
- No full 536,067-candle historical backtest was run for this architecture-only refactor. Historical performance for this refactored build therefore remains unverified until a dedicated full run is completed.

## 6. Main implementation files

New files:

- `src/xauusd_bot/systems/__init__.py`
- `src/xauusd_bot/systems/contracts.py`
- `src/xauusd_bot/systems/data.py`
- `src/xauusd_bot/period_sources.py` (`CompletedPeriodCandle`, `NativePeriodCandleFeed`)
- `src/xauusd_bot/systems/levels.py`
- `src/xauusd_bot/systems/trading.py`
- `src/xauusd_bot/systems/execution.py`
- `src/xauusd_bot/systems/analysis.py`
- `src/xauusd_bot/systems/runtime.py`
- `src/xauusd_bot/systems/event_ledger.py`
- `tests/test_system_architecture.py`
- `tests/test_event_ledger.py`
- `docs/PIPELINE_ARCHITECTURE_V2_IMPLEMENTED.md`

Existing files integrated:

- `src/xauusd_bot/backtest.py`
- `src/xauusd_bot/reporting.py`
- `src/xauusd_bot/main.py`
- `src/xauusd_bot/webui/static/app.js`
- `src/xauusd_bot/webui/runner.py`
- `src/xauusd_bot/webui/store.py`
- `src/xauusd_bot/webui/server.py`

## 7. Verification

The architecture-specific tests verify event sequencing, append-only resume, instrument and run isolation, numeric-only line records, Strategy consumption of numeric line values, absence of broker/data-feed access from TradingSystem, broker adapter delegation, read-only analysis, native-source replay integration, and a real simulated trade chain from line IDs through candidate, decision, order, fill and close. A paired replay with and without the ledger must return identical ``BacktestResult`` data. Web UI tests cover event artifact storage, failure/abort/recovery terminal records and HTTP export. The full test result is recorded in the Phase 1 delivery report; it must not be interpreted as a full-history profitability validation.
