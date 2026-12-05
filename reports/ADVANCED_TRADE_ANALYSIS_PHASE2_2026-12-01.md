# Trading Bot V2 — Phase 2 Advanced Trade Analysis

**Date:** 2026-12-01  
**Base:** `Trading-Bot-V2-Phase1-Event-Ledger.zip`  
**Scope:** Read-only post-execution analytics over closed trades, Phase 1 Event Ledger and provenance-verified M15 OHLC. No strategy or execution-policy change.

## 1. Implemented capabilities

### Decision funnel and rejection diagnostics

The analyzer counts strategy decisions; total, eligible and rejected candidates; candidate types; eligible candidates with/without an order intent; intents not placed; orders placed/rejected/filled/cancelled; cancellation failures; and closed trades. Rejection rule-reason counts only include ineligible candidates; all rule-reason counts are also retained separately. Blockers are counted only for rejected candidates. Candidate totals are reconciled against the totals carried by decision events.

### Timeframe-specific line analysis

Monthly and Weekly Candidate associations are separated using the `candidate.monthly` and `candidate.weekly` identifiers from Event Ledger payloads. A Confluence candidate is attributed once to its Monthly line and once to its Weekly line, never cross-counted in the opposite timeframe. Each line row includes candidate/eligible/rejected counts and the closed-trade performance associated with that exact Monthly or Weekly line ID.

### Trade breakdown and lineage

The report groups closed trades by BUY/SELL, setup kind, exit reason, Monthly line, Weekly line, exit hour and exit weekday. Time buckets use the configured display timezone (default `Asia/Tehran`). It also reports trade-quality flags such as ambiguous executions, entry-candle exits and missing reference/cycle IDs. Each closed trade is traced through Decision -> Candidate -> Order Intent -> Order Placed -> Fill -> Trade Closed; missing stages and total lineage coverage are explicit.

### MAE/MFE estimates

MAE and MFE are calculated only from complete M15 candles fully contained in the trade's entry/exit interval. Partial entry and exit candles are excluded. BUY uses Bid High/Low where Bid/Ask OHLC exists; SELL uses Ask High/Low. Values are XAUUSD quote-price distances, not account currency and not pips. If no complete M15 candle is available, the values are null, not zero. An execution dataset SHA-256 must be present in run provenance and match the selected file; missing or mismatched provenance, or a file that changes during analysis, withholds excursions. Entry and exit bars are excluded even when the engine records their timestamp at the exact M15 bar-open boundary. These are M15 OHLC estimates, not Tick-exact excursion measurements.

### Offline re-analysis

`xauusd-analyze-run web_runs/<RUN_ID> --output <new-report.json>` reads the run's existing `report.json`, `events.jsonl` and provenance-linked execution data. It never writes to the original run folder. Output uses exclusive creation and refuses to overwrite an existing path. Invalid/incomplete Event Ledgers remain reported as such and produce a non-zero exit status.

### Web UI integration

Completed and aborted Web UI runs attempt to create `trade_analysis.json`; report/meta expose analysis availability and the artifact is downloadable via `/api/runs/{id}/export/trade_analysis.json`. Analysis exceptions are isolated and do not change the already-determined trade execution result/status.

## 2. Safety and preservation

- `strategy_feedback_enabled` is always `false`.
- Analyzer runs after the run's event ledger has been finalized. It is not called by Strategy or Execution.
- No strategy, eligibility, confluence, order, broker, fill, SL/TP, session, or account rule was changed.
- Official configuration and all four market-data CSV files were preserved.
- `state/oos_exposure.jsonl` was not changed; baseline/current size is 55,217 bytes and SHA-256 is `907d1a1c5c87f48de6ae4aaa2b542fcd4ff1bf5b5cc1f65e32c2999021f3bb6d`.
- Official config hash remained `4e2ef201dab26b3d5008f7b581931c2c82db5f5380fe560fe4b7998a82736611`.
- Dataset hashes remained unchanged: 1M `acc3f4f956336c927beffd03a49326499ee9aa60ca1f655c7f5898d060bd3e67`; 1W `78034c94a5e8e319c92602a792e53698e92ad80dd931a580f45702233e8b840c`; M15 `746e5cf2a649a5c4acd11928dc5a65cf715d04510d2f7f2fe35f16469730e649`; 4H `80386546aacc15c204bb471c7a1325771ca771be14261f870024d44df1c63865`.
- Core Strategy, Confluence, Eligibility, Orders, Broker, State, Levels, Metrics, Risk, Session Calendar and Streaming modules are byte-identical to Phase 1.
- `events.jsonl`, `report.json`, trades and equity from previous runs are read-only inputs during offline re-analysis.
- The Phase 1 archive/report/manifest remain preserved.

## 3. Files added/modified

New files:
- `src/xauusd_bot/systems/advanced_analysis.py`
- `src/xauusd_bot/systems/analysis_cli.py`
- `scripts/analyze_run.py`
- `tests/test_advanced_trade_analysis.py`
- `docs/ADVANCED_TRADE_ANALYSIS_PHASE2.md`
- `reports/ADVANCED_TRADE_ANALYSIS_PHASE2_2026-12-01.md`

Modified files:
- `src/xauusd_bot/systems/__init__.py`
- `src/xauusd_bot/webui/store.py`
- `src/xauusd_bot/webui/server.py`
- `src/xauusd_bot/webui/runner.py`
- `src/xauusd_bot/webui/static/app.js`
- `tests/webui_fakes.py`
- `tests/test_webui_runner.py`
- `tests/test_webui_api.py`
- `pyproject.toml`
- `README.md`
- `docs/PIPELINE_ARCHITECTURE_V2_IMPLEMENTED.md`
- `docs/WEB_UI.md`
- `src/xauusd_bot.egg-info/SOURCES.txt` and `entry_points.txt` (packaging metadata)

No existing files were removed.

## 4. Verification

- Full suite: **568 passed, 0 failed, 0 skipped**.
- Python compileall: passed.
- JavaScript syntax check: passed.
- Wheel build: passed; package contains the Advanced Trade Analysis modules.
- Clean target-directory wheel installation and import: passed.
- CLI re-analysis: valid sample run generated a separate report; repeat attempt refused overwrite without changing the existing output.
- Web UI API export: `trade_analysis.json` was served through the explicit artifact allowlist.
- Analysis immutability tests: source trade objects, M15 data and Event Ledger hashes unchanged.
- MAE/MFE boundary tests: entry and exit candles are excluded even when event timestamps coincide with candle-open boundaries; absent provenance hashes do not produce excursions.
- OOS exposure ledger: 55,217 bytes and SHA-256 `907d1a1c5c87f48de6ae4aaa2b542fcd4ff1bf5b5cc1f65e32c2999021f3bb6d` before/after test run.

## 5. Limitations

- MAE/MFE use M15 OHLC and do not establish intrabar tick order, queue, latency, or actual fills.
- If no complete M15 candle falls inside a trade lifetime, MAE/MFE are null.
- A source hash must be present in run provenance to mark an excursion source as provenance-verified; without it, the report records `NOT_PROVIDED`.
- The analyzer reports recorded candidate and execution events; it cannot infer a decision/event that the engine never emitted.
- No full 536,067-candle backtest was rerun for this post-execution analysis-only phase. The preceding Phase 1 A/B validation remains the latest full historical behavioral comparison.
- No Tick ingestion, Tick execution, AI reviewer, chart rendering or automatic strategy feedback was added.
