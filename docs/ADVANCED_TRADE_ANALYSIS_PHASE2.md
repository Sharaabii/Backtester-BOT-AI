# Advanced Trade Analysis — Phase 2

This phase adds a read-only analysis layer on top of the Phase 1 per-run Event
Ledger. It does not change trade execution or Strategy decisions.

## Run artifact

Completed/aborted Web UI runs attempt to write:

```text
web_runs/<RUN_ID>/trade_analysis.json
```

The existing `report.json`, `trades.csv`, `equity.csv` and `events.jsonl` keep
their existing roles. The analysis artifact is independently downloadable from
the Web UI run details and the `trade_analysis.json` export route.

## Report sections

- `trade_summary`: trade count, wins/losses/break-even, gross profit, gross loss,
  gross P&L, net P&L, costs, win rate, profit factor and average net P&L. See
  *Financial statistic definitions* below for the exact basis of each field.
- `trade_breakdown`: side, setup, exit reason, Monthly line, Weekly line, exit
  hour and weekday in the configured display timezone.
- `trade_quality`: ambiguous executions, entry-candle exits, missing reference
  prices/cycle IDs, and trades with nonzero recorded costs.
- `decision_funnel`: decisions, candidate totals/eligibility, order intents,
  placements, fills, cancellations and closed trades.
- `rejection_analysis`: rule **validity** codes kept separate from rejection
  **causes**. `rule_validity_counts` and `rule_validity_by_eligibility` classify
  every candidate evaluation; a `VALID_*` code states that the candidate was
  legal and is never used as a rejection reason. `rule_rejection_counts` holds
  the non-`VALID_*` rule codes. `rejections.cause_counts` counts the rejected
  candidates naming each cause (a recorded blocker or a non-`VALID_*` rule code),
  `blocker_counts` is the blockers-only view, and
  `rejections.unclassified_candidates` counts rejections that recorded neither —
  those are never dropped. On the 2026-12-01 reference run the causes reconcile
  exactly: 7731 + 833 + 388 + 15 = 8967 rejected candidates.
- `line_analysis`: Monthly and Weekly line candidate exposure and realized
  closed-trade performance, kept timeframe-specific, plus an `attribution` block
  that states how candidates were assigned and lists any candidate that could
  not be assigned to a timeframe.
- `trade_lineage`: Decision -> Candidate -> Intent -> Placement -> Fill -> Close.
- `excursion_analysis`: per-trade and aggregate MAE/MFE estimates when a
  provenance-matched M15 execution feed is available, plus the `m15_spacing`,
  `temporal_coverage` and `verification_*` blocks described in
  *M15 spacing, temporal coverage and verification outcome*.
- `event_ledger_integrity`: event count, hash, sequence validation, terminal
  event and a machine-readable `integrity_status` (see
  *Event Ledger lifecycle validation* below).
- `schema_version`: numeric version of this document schema (see
  *Analysis schema version and historical artifacts*).

## MAE/MFE definition and limits

MAE/MFE are XAUUSD quote-price distances, not money or pips. Only complete M15
candles fully inside the trade lifetime are included; partial entry/exit bars are
excluded, including the entry bar when the engine timestamps a fill at the bar
open. BUY uses Bid high/low and SELL uses Ask high/low. No eligible bar means
null values, never a fabricated zero. A missing/mismatched provenance hash or a
source file that changes during analysis invalidates excursion values. M15 OHLC
cannot establish Tick-level order of prices, real fill, queue priority or
latency.

The execution file must carry both quote sides. The analyser classifies the CSV
header before measuring anything: a complete 12-column Bid/Ask header is used; a
single-price OHLC file, or a Bid/Ask header missing the Bid or Ask columns, is
reported as `SOURCE_LACKS_BID_ASK` with `missing_price_columns` and
`missing_price_sides`, and every MAE/MFE value stays `null`. Generic OHLC is
never substituted for a missing side, because that would give a BUY trade an
Ask-based extreme, or a SELL trade a Bid-based one. A genuine parser failure is
reported as `ANALYSIS_ERROR` and never changes the trading run's outcome.

## M15 spacing, temporal coverage and verification outcome

Four different questions are answered separately, and none of them implies
another:

| Question | Field |
|---|---|
| Is this the exact file the run recorded? | `source_hash_verified`, `source_sha256`, `source_hash_match_status` |
| Does the observed feed advance on the 15-minute grid? | `m15_spacing.status` |
| Were the candles inside each trade lifetime observed without an interval longer than 15 minutes? | per-trade `temporal_coverage_status`, aggregate `temporal_coverage.status` |
| Is the measurement therefore verified? | `verification_outcome` (+ `verification_reason_code`) |

### Source integrity

A matching SHA-256 proves **file identity** relative to the run's recorded
provenance. It says nothing about whether the file contains every candle it
should contain. The file is re-hashed after the scan; a change during analysis
invalidates every measured value.

### M15 spacing

`m15_spacing.status` is one of:

| Value | Condition |
|---|---|
| `VERIFIED_M15_SPACING` | At least two observed candles, at least one adjacent 15-minute pair, no interval shorter than 15 minutes, and no off-grid step. |
| `UNVERIFIED_M15_BAR_SPACING` | Candles were observed, but the series does not advance on the 15-minute grid. Measurements are withheld rather than estimated. |
| `INSUFFICIENT_BARS_TO_VERIFY_SPACING` | Fewer than two candles were observed, so there is no interval to verify. Measurements are withheld. |

The block also reports exact counts: `bars_scanned` (every complete M15 candle in
the dataset — the scan is not truncated at the last trade exit, because the
spacing verdict describes the dataset's observed grid), `intervals_observed`
(always `bars_scanned - 1` for adjacent scanned pairs; `bars_scanned_through_last_trade`
is kept only as a deprecated alias of `bars_scanned`),
`intervals_exactly_15_minutes`, `intervals_longer_than_15_minutes`,
`intervals_shorter_than_15_minutes`, `off_grid_intervals`,
`observed_gap_count`, `largest_observed_interval_minutes` and the
`observed_gap_minutes` distribution.

The presence of one adjacent pair is **not** evidence of complete temporal
coverage, which is why the verdict above is not the verification outcome on its
own. An interval longer than 15 minutes is recorded as an observed interval; it
is never described as a missing candle, data loss or a market closure.

### Temporal coverage

Coverage is computed only from the candles that are actually eligible for the
measurement (complete M15 candles strictly inside the trade lifetime, with the
entry and exit bars excluded). Each per-trade row carries:

| Field | Meaning |
|---|---|
| `eligible_m15_bars` | Complete M15 candles used for this trade (same value as `complete_m15_bars`). |
| `temporal_coverage_status` | `OBSERVED_CONTINUOUS`, `OBSERVED_GAPS`, `SINGLE_ELIGIBLE_BAR` or `NO_ELIGIBLE_BARS`. |
| `eligible_adjacent_m15_pairs` / `eligible_non_m15_intervals` | How many intervals between eligible candles are exactly 15 minutes, and how many are not. |
| `largest_internal_interval_minutes` | Largest interval between two eligible candles inside the lifetime. |
| `nominal_wall_clock_slots` | 15-minute wall-clock slots fully inside the lifetime on the UTC quarter-hour grid. Nominal slots, **not** expected tradable candles. |
| `unobserved_nominal_slots` | `nominal_wall_clock_slots - eligible_m15_bars`, floored at zero. |
| `expected_market_coverage` | Always `UNKNOWN`: no authoritative broker/session calendar is available, and a calendar derived from this same dataset is not independent evidence. |

The aggregate `temporal_coverage.status` is `INCOMPLETE` when at least one
measured trade shows an observed internal gap, `UNKNOWN` when a measured trade
has only a single eligible candle (no interval is observable), and `COMPLETE`
otherwise. A gap inside a lifetime is reported whether or not it is a weekend or
a holiday, because the analysis cannot tell the difference; the wording in the
warnings says exactly that.

### Verification outcome

`verification_outcome` (`VERIFIED`, `UNVERIFIED`, `FAILED`, `ERROR`,
`SOURCE_UNSUPPORTED`, `SOURCE_HASH_NOT_IN_PROVENANCE`, `NOT_AVAILABLE`) is
narrow: `VERIFIED` requires the source hash, a verifiable M15 grid **and**
complete observed coverage for every measured trade. Anything else is
`UNVERIFIED` with a `verification_reason_code`
(`M15_BAR_SPACING_UNVERIFIED`, `M15_BAR_SPACING_NOT_OBSERVABLE`,
`TEMPORAL_COVERAGE_INCOMPLETE`, `SOURCE_HASH_NOT_VERIFIED`) and human-readable
`verification_warnings`. Those warnings are the same sentences the CLI prints and
the Web UI shows.

When coverage is incomplete the MAE/MFE numbers are still published: they are a
lower bound over the observed candles, not a full-lifetime measurement, and they
are never replaced by zero.

## Re-analyze a saved run

```powershell
xauusd-analyze-run web_runs/<RUN_ID> --output reports/<RUN_ID>_trade_analysis.json
```

The command reads the saved run and does not rewrite it. If `--output` is used,
the destination is created exclusively; existing files are not overwritten.
Use `--execution-data` to point to a local copy of the M15 file only when its
SHA-256 matches the source hash stored in the run report.

### Exit-code contract

A written report is never presented as a successful analysis. When several
conditions apply, the lowest applicable code wins.

| Code | Meaning |
|---|---|
| `0` | The Event Ledger is valid (`VALID_COMPLETED` or `VALID_ABORTED`) and the report was produced. |
| `2` | Invalid input: bad arguments, missing run directory, unreadable `report.json`, unknown display timezone, or the `--output` destination already exists. |
| `3` | The report was produced, but the Event Ledger is `EMPTY`, `INCOMPLETE` or `CORRUPTED` (or disagrees with `meta.json`). |
| `4` | Provenance-backed execution-source verification failed: SHA-256 mismatch, the source changed during analysis, or the recorded dataset is missing. |
| `5` | The analysis failed unexpectedly, or a contained analysis error (for example an unparseable execution CSV) left measurements unavailable. |

A legitimate "measurement unavailable" outcome is **not** a failure: no
provenance hash (`SOURCE_HASH_NOT_IN_PROVENANCE`), a single-price source
(`SOURCE_LACKS_BID_ASK`) or a trade with no complete M15 candle exits `0` and
reports null values with an explicit status.

A degraded **verification** is not a failure either. When the M15 grid or the
trade-lifetime coverage cannot be verified, the report is still written and the
command still exits `0`; the limitation is printed to stderr and recorded in the
artifact (`verification_outcome = "UNVERIFIED"` plus `verification_warnings`).
The exit-code contract above is unchanged on purpose.

### Exit codes versus analysis status

The exit code is a **process** contract for automation; the Web UI status is a
**report** classification. They describe different layers and use different
vocabularies on purpose, so code `4` and status `DEGRADED` are compatible rather
than contradictory:

| Layer | Value | Meaning |
|---|---|---|
| exit code | `4` | provenance-backed execution-source verification failed, so an automated caller must not treat the run as verified |
| status | `DEGRADED` | the artifact is present and the ledger is valid, but the measurement is not fully verified: verification failed, the source is unsupported, no measurement was requested, none could be attempted, or coverage was incomplete |

`DEGRADED` is therefore broader than exit code `4`: it also covers
`SOURCE_LACKS_BID_ASK`, a missing provenance hash, an `UNVERIFIED` spacing or
coverage result and an aborted (partial) run, all of which exit `0` or `3`/`5`
depending on the ledger and the analysis outcome.
Neither vocabulary is changed by the analysis status model, and automation may
rely on the exit codes above.

## Event Ledger lifecycle validation

`read_event_ledger` validates structure **and** lifecycle. The recognised
terminal events are `RUN_COMPLETED`, `RUN_ABORTED`, `RUN_FAILED` and
`RUN_ABANDONED`, written by `EventLedgerWriter.finish`. `valid` is true only for
a ledger in which every record passes validation *and* exactly one recognised
terminal event is the last record.

| `integrity_status` | `valid` | Meaning |
|---|---|---|
| `VALID_COMPLETED` | yes | Terminated normally. |
| `VALID_ABORTED` | yes | Terminated by the engine's supported abort path; still analysable. |
| `VALID_FAILED` | yes | Terminated by a recorded failure. |
| `VALID_ABANDONED` | yes | Terminated as abandoned by startup recovery. |
| `INCOMPLETE` | no | Records are sound but no terminal event was written. |
| `CORRUPTED` | no | Truncated record, invalid JSON, bad sequence/identity, duplicate terminal event, or any event after the terminal event. |
| `EMPTY` | no | The file has no records. |
| `UNAVAILABLE` | no | The file could not be read or does not exist. |
| `RUN_STATUS_MISMATCH` | no | The terminal event contradicts the status recorded in the run's `meta.json` (offline re-analysis only). |

An invalid ledger returns no records to the analyser, so the funnel is empty by
construction, and the analysis is labelled `INVALID` in the Web UI rather than
completed.

## Financial statistic definitions

Every per-trade figure uses the realised **net** P&L of `ClosedTrade.net_pnl`,
which already includes the modelled spread/commission/slippage/swap costs:

- `gross_profit` — sum of the net P&L of winning trades (positive).
- `gross_loss` — absolute value of the summed net P&L of losing trades.
- `profit_factor` — exactly `gross_profit / gross_loss`; `null` with
  `profit_factor_defined = false` when there is no losing trade (or no trade).
  No NaN or Infinity is ever written.
- `net_pnl` — sum of net P&L; `average_net_pnl` — mean net P&L.
- `gross_pnl` — separate before-cost total: the sum of every trade's
  `gross_pnl`, i.e. what `metrics.compute_metrics` reports as `gross_profit`.
- `wins`, `losses`, `breakeven`, `win_rate` — classification by net P&L.

A non-finite source value raises `AdvancedAnalysisError` instead of producing an
invalid JSON document.

## Monthly/Weekly candidate attribution

Candidate exposure is joined to a line by the candidate's own
`candidate.monthly` / `candidate.weekly` level ID. This is the only source used
for modern ledgers, and it is why a Confluence candidate is counted once in
Monthly and once in Weekly instead of in both tables from a combined `line_ids`
list.

Payloads written before those fields existed fall back to the event's
`line_ids`, resolved **only** through the ledger's own
`NUMERIC_LINE_SNAPSHOT_PUBLISHED` records, whose `payload.lines[].timeframe`
states each line's timeframe. A single-line `STANDALONE_MONTHLY` /
`STANDALONE_WEEKLY` candidate whose line was never published may use its
candidate kind, which states the timeframe itself.

The resolved line(s) are then used exactly as above; every identifier the
published snapshots do not place in exactly one timeframe is left unresolved
and never guessed.

What happens to a candidate therefore depends on how much of it could be
resolved. `line_analysis.attribution.counts` records which path was taken, and
`line_analysis.attribution.unattributed` lists every candidate that still has an
unresolved identifier:

- **Successfully attributed (modern).** The candidate carries its own
  `monthly`/`weekly` fields. It is counted once in each table it names and is
  never listed as unattributed (`counts.modern_candidate_fields`).
- **Successfully attributed (legacy).** Every `line_id` resolves to exactly one
  timeframe, or a single-line `STANDALONE_*` candidate is resolved from its kind.
  It is counted in the matching table(s) and is not listed as unattributed
  (`counts.legacy_line_ids` / `counts.kind_fallback`).
- **Partially resolved legacy candidate.** Some `line_ids` resolve and at least
  one does not. This is the case the earlier wording misdescribed: the resolved
  line **is** counted in its timeframe table, and the same candidate **is also**
  reported as unattributed with its unresolved IDs. It increments both
  `counts.legacy_line_ids` (or `counts.kind_fallback`) and `counts.unattributed`,
  so `unattributed_candidates` counts candidates with remaining unresolved
  identifiers, not candidates that are absent from both tables.
- **Fully unattributed candidate.** No `line_id` resolves and there is no
  usable evidence. It is not counted in either timeframe table and appears in
  `unattributed` (`counts.unattributed`).
- **Ambiguous candidate.** A `line_id` published under more than one timeframe is
  treated as unresolved, because assigning it would require guessing; it is not
  counted for that identifier and is listed in `unattributed` with the
  conflicting IDs in `unresolved_line_ids`.

Each entry in `line_analysis.attribution.unattributed` carries the candidate ID,
its `line_ids`, the unresolved IDs and a reason. Timeframes are never inferred
from an identifier pattern, and no candidate is ever counted twice inside one
timeframe table.

## Analysis status in the Web UI

The trading run's status and the analysis's status are separate values:

| `advanced_trade_analysis.status` | Meaning |
|---|---|
| `COMPLETED` | Artifact written, ledger valid, and the measurement is verified: source hash matched, the M15 grid was verifiable, and every measured trade shows no observed internal gap. |
| `DEGRADED` | Artifact written and ledger valid, but the analysis is partial (aborted run), MAE/MFE could not be measured, or the result is `UNVERIFIED` (spacing or coverage not established). |
| `INVALID` | Artifact written for diagnostics, but the Event Ledger is not trustworthy. |
| `UNAVAILABLE` | No analysis was produced; the run itself is unaffected. |
| `FAILED` | Building or storing the artifact raised an error. |

The status, the ledger integrity status and any warnings are stored in
`report.json` (`advanced_trade_analysis`), in the run summary
(`advanced_trade_analysis_status`, `advanced_trade_analysis_warnings`) and shown
as a badge plus a notice in the run detail. The download link is offered only
when the artifact was registered in the run's metadata, and the export route
refuses an unregistered `trade_analysis.json` even if the file exists.

## Analysis schema version and historical artifacts

Every newly generated artifact carries a numeric top-level `schema_version`
(currently `2`, exposed as `advanced_analysis.ANALYSIS_SCHEMA_VERSION`). It
versions the document schema itself and is deliberately separate from:

- `analysis_version` (`advanced_trade_analysis_v1`), the identifier of the
  analysis method, which this field does not change; and
- the Event Ledger's own `schema_version`, which versions ledger records.

Because the field was added after the first Phase 2 artifacts were written, its
absence identifies a document written by an older build. Consumers must not
infer the schema from field presence alone.

Version history:

| Version | Change |
|---|---|
| `1` | First versioned document (Phase 2.1). |
| `2` | Phase 2.2 adds `m15_spacing`, `temporal_coverage`, `verification_reason_code` and `verification_warnings`, adds `temporal_coverage_status` / `nominal_wall_clock_slots` / `unobserved_nominal_slots` / `expected_market_coverage` to every per-trade row, and narrows `VERIFIED` so it no longer follows from the dataset hash or a single adjacent M15 pair. |

All version-2 additions are additive: a reader written for version `1` finds
every key it used unchanged, and a version-2 reader must treat the new keys as
optional when reading an older document.

### Historical artifacts

Artifacts already stored under `web_runs/<RUN_ID>/trade_analysis.json` (and any
copy exported from them, such as the root-level
`20261201T185244Z-3dd83917-trade_analysis.json`) are **historical documents**.
They are preserved byte-for-byte; they are not migrated, rewritten, deleted or
made to look current.

A historical artifact can differ from the current schema in ways that matter:

- `trade_summary.gross_profit` may use the older meaning (the before-cost total
  now published as `gross_pnl`), so it is not comparable with a current
  `gross_profit` (the summed net P&L of winning trades);
- `rule_reason_counts` / `all_rule_reason_counts` may appear instead of the
  current `rule_validity_counts`, `rule_rejection_counts` and
  `rejections.cause_counts`;
- integrity, warning and `schema_version` fields introduced later may be absent.

Read such a document together with the run it belongs to (`report.json`,
`meta.json`) and treat any financial field with the historical meaning above.
When a current-schema artifact is needed, generate a new one through the existing
safe CLI workflow, which never writes into the run directory and never overwrites
an existing file:

```powershell
xauusd-analyze-run web_runs/<RUN_ID> --output reports/<RUN_ID>_trade_analysis.json
```

The run's own `report.json`, `events.jsonl`, `trades.csv`, `equity.csv`,
`meta.json` and OOS exposure records are never modified by that command.

## Safety boundary

`strategy_feedback_enabled` is always false. The analyzer has no API to modify
strategy settings, state, orders or execution. A suggested strategy change must
be handled in a separately approved research/validation cycle.
