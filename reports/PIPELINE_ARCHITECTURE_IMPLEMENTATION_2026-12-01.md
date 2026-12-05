# Trading Bot V1.5 — Modular Pipeline Architecture Implementation

**Date:** 2026-12-01  
**Base:** `Trading-Bot-V1.5-updated.zip`  
**Base SHA-256:** `d68e8ef6677b9224643824646e64170cc3582b6ca826aff50bafe4cb2b91606a`  
**Implementation scope:** Architecture separation and post-execution reporting. No strategy-rule or execution-policy redesign.

## 1. Implemented architecture

The project now composes five systems inside one Python process as a **modular monolith**:

```text
Data System
  ├─ M15 execution-candle events
  └─ native completed 1M / 1W candle events
          |
          v
Numeric Line Generation System
  └─ computes numeric Monthly / Weekly LevelSets
          |
          v
Trading Decision System
  └─ consumes numeric line values and emits StrategyDecision / order intents
          |
          v
Execution System
  └─ delegates to the existing PaperBroker adapter
          |
          v
Post-Execution Trade Analysis System
  └─ builds a descriptive report from closed trades and execution events
```

`TradingRuntime` is the composition root. `backtest.run_replay` remains the chronological orchestrator because it owns the open / intrabar / close phases and state transitions. The five systems are explicit application boundaries, not independent processes or network services.

## 2. System details

### Data System

Files:
- `src/xauusd_bot/systems/data.py`
- `src/xauusd_bot/period_sources.py`

`NativePeriodCandleFeed` owns reading, validation, source hashing and causal publication of the native Monthly and Weekly candle files. It emits `CompletedPeriodCandle` records only once each period's exclusive end is at or before the replay clock.

`CandleDataSystem` also wraps the existing M15 `ReplayFeed` and emits `BarOpenEvent` followed by `CompletedCandleEvent`. M15 remains an execution-price feed; it is not used to calculate native Monthly or Weekly levels. The 4H dataset remains present but is not connected to the active pipeline.

**Current data limitation:** all four supplied CSVs already contain OHLC candle records. The archive does not contain raw Tick / quote events from which a new M15 candle builder could be implemented and validated. This phase therefore builds the candle-event pipeline around the existing candle files; it does not fabricate a raw-tick candle builder.

### Numeric Line Generation System

Files:
- `src/xauusd_bot/systems/levels.py`
- `src/xauusd_bot/systems/contracts.py`

The Line System no longer opens CSV files. It receives completed native candle records from the Data System and runs the existing `compute_levels()` formula. The `NativePeriodLevelFeed` class is retained only as a backwards-compatible combined helper for legacy direct callers/tests; the active replay, CLI level/candidate commands and `native_levels_as_of()` helper use the split Data System -> Line System flow:

`Level[i] = Low + i * (High - Low) / 8`, for `i = 0..8`.

- Monthly levels are derived only from `data/XAUUSD_1M.csv`.
- Weekly levels are derived only from `data/XAUUSD_1W.csv`.
- M15 and 4H are not used in line calculation.

`NumericLineSnapshot`, `NumericLine` and `LineBook` are **numeric data contracts** containing prices, line IDs, source period, publication time and source-file hash. They are not images, screenshots, rendered chart geometry or visual input to the trading system. The Trading System receives ordinary numeric `LevelSet` values. No chart renderer or visual line inspector was added.

### Trading Decision System

File: `src/xauusd_bot/systems/trading.py`

`TradingSystem` receives a `LineBook`, replay time, `BotState` and numeric market reference price. It delegates to the existing pure `Strategy` and returns a `StrategyDecision` containing the unchanged cycle result, the numeric line snapshot IDs used for audit, and order intents. It has no broker or data-feed reference and receives no image or chart object.

### Execution System

File: `src/xauusd_bot/systems/execution.py`

`ExecutionSystem` is an explicit broker-adapter façade. The current backtest composition uses the existing `PaperBroker`; order matching, Bid/Ask behavior, cancellation confirmation, entry-candle policy, EOD handling and accounting remain delegated to that implementation. The façade preserves compatibility with broker adapters that expose either the one-argument `process_bar(candle)` contract or the optional `fill_observer` argument.

This architectural boundary does not make the existing MT5 integration Live-ready. Existing MT5 implementation gaps and live safety gates are unchanged.

### Post-Execution Trade Analysis System

File: `src/xauusd_bot/systems/analysis.py`

After a successful replay, `TradeAnalysisSystem` reads closed-trade records and execution events. It reports:
- overall totals, win/loss counts, gross/net P/L, costs, win rate and profit factor;
- results by BUY / SELL, setup kind, exit reason, Monthly line and Weekly line;
- results by exit hour and weekday in the configured display timezone;
- average, median, minimum and maximum holding duration;
- execution-flow counts and data-quality flags.

The analysis is descriptive and read-only. `strategy_feedback_enabled` is false. It has no method to change strategy settings, decisions, state or broker behavior. Analysis is present in `BacktestResult.to_dict()`, CLI reporting and the Web UI run-detail report.

## 3. Files changed

### Added

- `src/xauusd_bot/systems/__init__.py`
- `src/xauusd_bot/systems/contracts.py`
- `src/xauusd_bot/systems/data.py`
- `src/xauusd_bot/systems/levels.py`
- `src/xauusd_bot/systems/trading.py`
- `src/xauusd_bot/systems/execution.py`
- `src/xauusd_bot/systems/analysis.py`
- `src/xauusd_bot/systems/runtime.py`
- `tests/test_system_architecture.py`
- `docs/PIPELINE_ARCHITECTURE_V2_IMPLEMENTED.md`
- `reports/PIPELINE_ARCHITECTURE_IMPLEMENTATION_2026-12-01.md`

### Modified

- `README.md`
- `src/xauusd_bot/backtest.py`
- `src/xauusd_bot/main.py`
- `src/xauusd_bot/period_sources.py`
- `src/xauusd_bot/reporting.py`
- `src/xauusd_bot/webui/static/app.js`

No existing files were removed.

## 4. Preserved behavior and files

No changes were made to:
- `src/xauusd_bot/strategy.py`, `confluence.py`, `eligibility.py`, `orders.py`, `levels.py` or `broker.py`;
- the official configuration in `config/`;
- the Monthly, Weekly, M15 or 4H datasets;
- historical report/run contents already present in the baseline;
- the operational OOS log.

The original baseline ZIP and the three original Library files remain unchanged. The source archive comparison found 8 modified files, 11 added files and 0 removed files. The two additional modified files are setuptools package metadata (`src/xauusd_bot.egg-info/PKG-INFO` and `SOURCES.txt`), refreshed so the newly added systems package is included in source-distribution metadata. The four market-data CSV files are byte-identical to the source ZIP.

OOS state check:
- baseline ZIP member: 55,217 bytes, SHA-256 `907d1a1c5c87f48de6ae4aaa2b542fcd4ff1bf5b5cc1f65e32c2999021f3bb6d`;
- working copy after tests: 55,217 bytes, same SHA-256;
- result: byte-for-byte identical; no test append or removal observed.

Dataset/config hashes in this implementation copy:
- `data/XAUUSD_1M.csv`: `acc3f4f956336c927beffd03a49326499ee9aa60ca1f655c7f5898d060bd3e67`
- `data/XAUUSD_1W.csv`: `78034c94a5e8e319c92602a792e53698e92ad80dd931a580f45702233e8b840c`
- `data/XAUUSD_15m.csv`: `746e5cf2a649a5c4acd11928dc5a65cf715d04510d2f7f2fe35f16469730e649`
- `data/XAUUSD_4h.csv`: `80386546aacc15c204bb471c7a1325771ca771be14261f870024d44df1c63865`
- `config/default.yaml`: `4e2ef201dab26b3d5008f7b581931c2c82db5f5380fe560fe4b7998a82736611`

## 5. Verification

- Full Python test suite: **549 passed, 0 failed**.
- Architecture-specific tests: **6 passed**.
- JavaScript syntax validation (`node --check src/xauusd_bot/webui/static/app.js`): passed.
- Python bytecode compilation (`python -m compileall -q src tests`): passed.
- Wheel build: passed with the locally installed build backend and no build isolation. All eight `xauusd_bot.systems` modules were present in the wheel.
- Clean target-directory wheel installation and import of all system contracts: passed.
- CLI native level smoke test at `2026-11-28 22:51:00 Asia/Tehran`: passed; displayed Monthly 2026-10 and Weekly 2026-W47 native line values.
- Native line causal test: a Weekly candle is published only after its week closes; Monthly remains unavailable until its month closes.
- M15 poison test: extreme M15 High/Low values do not change native Monthly line prices.

## 6. Not performed / remaining limits

- The full 536,067-candle historical backtest was not run for this architecture-only refactor. The architecture and tests pass, but the refactored full-history P/L and performance have not been independently revalidated.
- No raw Tick-to-candle construction was added because the baseline archive contains no Tick dataset/provider.
- No chart renderer, visual snapshots, image input or AI reviewer was added; these remain deferred.
- This refactor does not complete the MT5 Live adapter or validate real broker sessions/costs.
- Passing tests does not establish strategy profitability or live-trading readiness.
