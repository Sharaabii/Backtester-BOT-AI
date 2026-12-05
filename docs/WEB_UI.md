# Local Backtest and Broker-Simulation Web UI

A localhost-only interface for manually running and reviewing the existing
XAUUSD historical backtest engine. It does not connect to a live broker, place
real orders, optimize parameters automatically, or enable MT5 Live trading.

## 1. Launch

From the project root:

```powershell
cd "<project root>"
.\.venv\Scripts\python.exe -m xauusd_bot.webui
```

Open `http://127.0.0.1:8765/`. The server refuses non-loopback binding; do not
expose it through a tunnel or reverse proxy. Stop with Ctrl+C.

Options include `--port`, `--host` (loopback only), `--project-root`,
`--runs-root`, `--config` and `--verbose`.

## 2. Main pages

- **Dashboard:** latest run, closed-trade counts, net P/L, recent runs and
  warnings.
- **Manual Backtest:** dataset/date range, SL/TP and the single unresolved
  strategy input `confluence_tolerance_pips`.
- **Broker Simulation:** editable hypothetical account, session, execution-cost
  and rollover assumptions.
- **Results:** run metrics, equity/drawdown, BUY/SELL split, monthly P/L,
  warnings and sortable/filterable trade details.
- **History:** previous runs and their terminal statuses.
- **Compare:** side-by-side comparison of up to eight saved runs.
- **Settings & About:** current baseline and research partitions.

## 3. Manual backtest inputs

The user chooses the M15 execution dataset, date range, SL/TP and an experimental
confluence tolerance. Monthly/Weekly reference lines are not selected here:
they are always sourced from the configured native `XAUUSD_1M.csv` and
`XAUUSD_1W.csv` files. H4 is not offered as an execution dataset. Date inputs
and displayed run timestamps use Iran Standard Time (`Asia/Tehran`); the
hypothetical session calendar uses New York time (`America/New_York`).

The tolerance remains unresolved in `config/default.yaml`; entering it for a
run does not approve or persist it as an official strategy value.

Entry Reference and Credit Ownership are not controls:

- BUY automatically selects the highest-priced eligible line in a confluence
  zone.
- SELL automatically selects the lowest-priced eligible line.
- A confirmed fill consumes both member-line credits for the filled direction.
- Standalone Monthly trades consume only their own directional credit.

The Review page shows the effective values and the automatic rules. It also
marks manual runs as experimental, displays the hypothetical broker profile,
shows which costs remain unmodelled, and warns when the selected date range
overlaps the configured OOS partition.

## 4. Broker Simulation panel

The Broker Simulation page edits a profile stored separately at:

`state/broker_simulation_profile.json`

Saving the profile does not edit `config/default.yaml`, change the original
strategy parameters, or enable MT5/Live.

### Account assumptions

- Account currency: USD only in the current P/L engine.
- Initial balance.
- Contract size in ounces per 1.00 lot.
- Leverage.

The default contract size (100 oz/lot) and leverage (1:100) are hypothetical
and unverified. Leverage is informational only. Used margin, free margin,
margin calls and stop-out are not implemented.

### Trading session and overnight flat

V1 requires positions to be flat before the nightly session close and pending
entries to be cancelled beforehand. The panel lets the user edit:

- IANA timezone, including DST rules;
- local session close time;
- a mandatory Monday-Friday flat schedule (the weekdays cannot be omitted);
- pre-close buffer in M15-aligned increments.

The daily-flat rule cannot be disabled or weakened by omitting a weekday. The default 17:00
`America/New_York` schedule is a synthetic assumption inferred from the data's
session gaps, not verified broker hours. The default profile closes Monday to
Friday. The schedule must be checked against the eventual broker before Demo.

If the dataset skips the configured pre-close window while an open position or
pending order remains, the replay aborts with `SessionCloseMissed`; it does not
invent a close price or carry exposure silently. Pending cancellation is
confirmed before positions are closed.

### Session calendar preview and CSV

The Broker Simulation page includes a **Calendar preview and CSV exchange**
card:

- pick a start/end date (maximum three years per preview) and list every
  scheduled flatten deadline with its local time (DST applied) and UTC time;
- see how many sessions are regular, how many are early closes, and which dates
  the calendar treats as closed;
- export the current holidays/early closes as CSV
  (`date,status,close_time,buffer_minutes,description,source,confirmed`);
- import a CSV into the holiday/early-close editors. Imported rows only take
  effect when the profile is saved, and are marked `source=csv_import`,
  `confirmed=false`.

Every preview carries the fingerprint of the effective calendar and the label
`SIMULATED / NOT VERIFIED AGAINST A REAL BROKER`. Quote freshness (maximum quote
age and the stale-quote policy) is shown in the same panel; it is part of the
calendar fingerprint recorded with each run.

### Costs and rollover

- **Fallback spread:** only for single-price datasets. The primary M15 Bid/Ask
  OHLC already contains both quote sides; the configured fallback is not
  deducted a second time.
- **Commission:** an explicit basis is required — *per 1.00 lot round turn* or
  *per 1.00 lot per side* (converted to one round turn). Per-order and percentage
  commission are refused rather than guessed; blank means `NOT MODELLED`.
- **Commission minimum:** optional USD floor applied to one closed trade's
  round-turn commission (one closed trade = one order round trip).
- **Slippage:** adverse price assumption on market/stop exits; blank means
  `NOT MODELLED`. Entry slippage and per-lot slippage are not implemented.
- **Margin:** not modelled. `margin.mode` only supports `not_modelled`;
  margin-call/stop-out percentages are recorded as reference values and are
  never enforced.
- **Swap BUY/SELL:** signed USD amount per 1.00 lot per rollover night; blank
  means unmodelled.
- **Rollover:** local time/timezone and chargeable weekdays.
- **Triple swap:** chargeable weekday and multiplier.

These inputs are scenario assumptions until verified against the selected
broker's contract and account specifications. The panel does not download or
retrieve broker information.

### Profile application

The CLI `backtest`, CLI `paper`, CLI `experiments` and Web UI runs apply the
saved profile to a per-run Settings object. If no profile has been saved, they
use the clearly labelled hypothetical default in memory. The YAML file is
never modified by this overlay. The original account/default values remain in
`config/default.yaml` as the baseline configuration.

## 5. Research OOS exposure

The configured research partitions are:

| Period | Dates |
|---|---|
| Development | 2005-01-01 to 2014-12-31 |
| Validation | 2015-01-01 to 2019-12-31 |
| OOS | 2020-01-01 to 2026-01-30 |

Any manual run overlapping OOS displays a warning and the count of previously
recorded exposures. CLI Backtest/Paper and Experiments also append exposure
records when their date range overlaps OOS.

The append-only log is stored at `state/oos_exposure.jsonl`. Each entry records
the source/run id, date range, dataset hash, source-tree hash, effective
settings hash and prior exposure count. This is a transparency measure, not a
lock: it does not prevent repeated OOS runs. Repeated inspection and tuning
based on OOS outcomes can compromise independent evidence.

A full-history run is not an independent OOS test.

## 6. Streaming execution

The runner creates a `CsvReplayFeed` and calls the chronological `run_replay`
engine. It does not turn the production CSV into a full candle list or
precompute a complete Monthly/Weekly level table.

## Advanced Trade Analysis (Phase 2)

Completed and aborted runs attempt to publish `trade_analysis.json` beside the
other run artifacts. The Results/run-detail area exposes **Advanced Trade
Analysis** as a downloadable JSON file. The report reads the immutable
`events.jsonl`, closed trades and the execution CSV recorded in run provenance.
It does not run inside the strategy decision path and cannot change orders,
positions, settings or execution.

The analysis has its own status, shown next to the run status badge and never
confused with it: `COMPLETED` (valid ledger and a fully verified measurement:
matched source hash, verifiable M15 grid, no observed internal gap in any
measured trade), `DEGRADED` (valid ledger, but a partial run, MAE/MFE that were
not measured - including when no measurement was requested because the run
records no execution-dataset SHA-256, or none could be attempted because no
closed trade or feed existed - or a measurement the analyzer reports as
`UNVERIFIED` because the M15 grid or the trade-lifetime coverage could not be
established),
`INVALID` (the Event Ledger is empty, incomplete or
corrupted, so the artifact is kept only for diagnostics), `UNAVAILABLE` (no
artifact produced) and `FAILED` (generation or storage error). The status and
its warnings come from the run summary (`advanced_trade_analysis_status`,
`advanced_trade_analysis_warnings`) and are also stored in `report.json`. The
warning text for a degraded verification is produced by the analyzer itself, so
the badge, the notice, the CLI stderr notice and `trade_analysis.json` always
state the same limitation. An `UNVERIFIED` result still publishes the MAE/MFE
values it could measure; they are labelled as observed-coverage estimates rather
than being silently presented as complete. The
download button appears only for a registered artifact, and the export route
returns 404 for a `trade_analysis.json` the run never registered.

The report includes the candidate/decision/order/fill funnel, rejection reasons,
Monthly and Weekly line-level candidate and realized-trade statistics, traceable
trade lineage, trade breakdowns by side/setup/exit reason/line/exit hour/weekday,
and MAE/MFE where valid execution data is available. MAE/MFE are M15 OHLC
price-distance estimates, not Tick-level measurements. They use Bid ranges for
BUY and Ask ranges for SELL, exclude partial entry/exit candles (including a
bar whose open time equals the recorded entry time), and require the execution
dataset SHA-256 to match provenance. An unavailable or mismatched source is
shown as unavailable; it is not silently substituted.

A stored run can be re-analyzed offline with `xauusd-analyze-run`. This creates
a separate report and refuses to overwrite an existing output path. It does not
modify `report.json`, `events.jsonl`, trades, equity, the OOS exposure ledger or
any strategy/execution state.

At each M15 bar open, Strategy receives only current Bid/Ask Open values,
completed Monthly/Weekly level sets, timestamp and state. The current candle's
High/Low/Close are parsed and delivered only after the open-phase decision has
completed. The broker then uses the completed OHLC to simulate fills/exits for
the interval. The next CSV row is not read until the current close phase ends.

A newly placed pending order may fill later in the same candle after its Open;
this is causal and is not a retroactive fill.

## 7. Run storage and provenance

Each run is stored under `web_runs/<run_id>/`:

```text
meta.json      request, effective settings, status, summary, provenance
report.json    engine report or ABORTED partial report
trades.csv     closed trades
 equity.csv    equity curve
```

New Web UI runs record a provenance block with:

- engine, strategy-specification, execution-policy and cost-model versions;
- dataset name, SHA-256 and timestamp range;
- source-tree SHA-256 and effective-settings SHA-256;
- broker profile SHA-256, profile schema version and the full profile snapshot;
- session-calendar fingerprint and the calendar description;
- streaming mode (`CsvReplayFeed`), bar event ordering, entry-candle policy;
- experimental flag, OOS-overlap flag and run kind.

They also record the research-governance context. Historical run records remain
readable even if they lack these newer provenance fields; missing provenance is
reported as unknown rather than guessed.

Run IDs are unique and stored files are not overwritten. The server recovers
interrupted RUNNING jobs as ABANDONED. Aborted runs are stored as ABORTED with
partial trades/state and a failure reason, not as completed results.

## 8. Result definitions and execution warnings

BUY and SELL counts are closed trades grouped by `trade.side`; pending orders,
candidates and order events are not trades. Open positions are not included in
closed-trade counts. Engine `END_OF_DATA` closures count as closed trades.

The engine uses Bid/Ask directly when available and never charges the fallback
spread twice. The entry-candle conservative policy does not credit TP in the
entry candle; if the SL quote is touched it assumes a conservative stop, and if
both are touched the stop wins. M15 OHLC cannot reveal the true tick sequence.

Reports clearly identify costs not modelled, including commission, slippage,
swap, and any unverified broker profile assumptions. Leverage remains
informational; margin and stop-out are not simulated.

## 9. API

All API responses are JSON. Mutations are same-origin and inputs are validated
server-side.

| Method | Path | Purpose |
|---|---|---|
| GET | `/api/health` | Server/run liveness |
| GET | `/api/bootstrap` | Datasets, baseline settings, broker profile, OOS exposure count |
| GET | `/api/overview` | Dashboard totals |
| GET | `/api/runs` | Run history and filters |
| POST | `/api/preview` | Validate and describe effective settings |
| POST | `/api/runs` | Submit one manual run (202) |
| GET | `/api/runs/{id}` | Metadata, summary and status |
| GET | `/api/runs/{id}/report` | Stored report |
| GET | `/api/runs/{id}/export/{report.json\|trades.csv\|equity.csv\|events.jsonl\|trade_analysis.json}` | Export run artifacts |
| GET | `/api/compare?ids=a,b&format=csv` | Run comparison |
| GET | `/api/broker-profile` | Read hypothetical broker simulation profile |
| POST | `/api/broker-profile` | Validate and save the hypothetical profile |
| GET | `/api/broker-profile/calendar?start=&end=` | Deadline/DST/closure preview for a range |
| POST | `/api/broker-profile/calendar` | Parse `{"csv": "..."}` into calendar entries (does not save) |
| GET | `/api/broker-profile/calendar.csv` | Export holidays and early closes as CSV |

Request bodies are capped at 64 KiB. Unknown routes return 404, unsupported
methods 405, and path traversal attempts are rejected. The server is
single-process/one-run-at-a-time by design.

## 10. Legacy records and limitations

Older `web_runs` records remain available but may predate the current streaming,
zone-wide credit, provenance and conservative entry-candle policies. Compare
only runs whose effective settings, engine source hash, dataset hash and
execution policy are compatible. The legacy report inventory is documented in
`reports/README.md`.

Remaining limitations:
- Browser/server is local only; no authentication or remote access is provided.
- No run-cancel control or multi-job queue.
- Weekly period alignment against the exact TradingView chart symbol is not yet
  verified.
- January 2005 Monthly leading-period completeness remains conservatively
  unresolved.
- Tick-level intrabar ordering requires Tick Bid/Ask data.
- Broker-specific costs and session times must be supplied/verified.
- MT5 Demo/Live execution is not enabled by this UI.

## Tests

```powershell
.\.venv\Scripts\python.exe -m pytest -p no:cacheprovider -o addopts=""
```

The Web UI tests cover profile APIs, runner lifecycle, run storage, partial
ABORTED results, duplicate submission, path traversal and loopback-only
binding. Browser-level rendering should also be checked for the deployed local
runtime when frontend or browser contracts change.
