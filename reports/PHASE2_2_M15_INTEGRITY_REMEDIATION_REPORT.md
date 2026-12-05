# Phase 2.2 — M15 Data Integrity, Temporal Coverage, MAE/MFE Verification & Remediation

**Date:** 2026-12-02
**Project:** `E:\Trading bot\Trading-Bot-V2-Phase2-Advanced-Trade-Analysis`
**Previous milestone:** Phase 2.1 — Audit Findings Remediation
**Reference audit:** `%TEMP%\TradingBotV2_Phase2_2_M15_Audit_Report.md` (read-only audit)
**Scope:** Advanced Trade Analysis and its reporting/verification pipeline only.

---

## A. Executive summary

**Overall verdict.** The false-positive verification reported by the audit is real, reproduced, and fixed. The analysis now separates four different questions that previously collapsed into one: dataset file identity, M15 grid cadence, observed trade-lifetime coverage, and the resulting verification outcome. `VERIFIED` no longer follows from a matching dataset hash or from the existence of a single adjacent 15-minute pair.

**Confirmed defects (all corrected)**

| # | Defect | Where | Impact |
|---|---|---|---|
| 1 | Spacing statuses fell through to `VERIFIED` | `_verification_outcome` | A run whose spacing could not be verified was labelled `VERIFIED`, `COMPLETED` and warning-free (CLI exit `0`) |
| 2 | Spacing "verification" was `consecutive_m15_pairs > 0` | `_calculate_excursions` | One pair anywhere in the file counted as proof of the whole grid; no continuity or coverage metric existed |
| 3 | `_DEGRADING_EXCURSION_OUTCOMES` omitted `UNVERIFIED` | `webui/runner.py` | Latent: even a produced `UNVERIFIED` result could have reached `COMPLETED` |
| 4 | The excursion scan stopped at the last trade's exit | `_calculate_excursions` | The spacing sample — and therefore the verdict — depended on how short the final trade happened to be |
| 5 | Per-trade rows carried no coverage information | `_calculate_excursions` | `complete_m15_bars` conflated "measured" with "fully covered"; a trade with unobserved interior intervals looked complete |

**Implemented fixes**

- A narrow `VERIFIED` requiring all of: provenance hash match, a verifiable M15 grid, and complete observed coverage for every measured trade.
- A new `m15_spacing` block with exact interval accounting, and a new `temporal_coverage` block with per-trade `temporal_coverage_status`, `nominal_wall_clock_slots`, `unobserved_nominal_slots` and `expected_market_coverage`.
- Whole-feed scanning (the verdict no longer depends on trade truncation).
- Analyzer-authored `verification_warnings`, shared by the JSON artifact, the CLI stderr notice and the Web UI — one message source, three consumers.
- Analysis document schema raised to `2` (additive); exit-code contract unchanged.

**Real run `20261201T185244Z-3dd83917`.** All financial figures and **all 1,040 per-trade MAE/MFE values are unchanged**. The verdict legitimately changes: 13 of 829 measured trades contain an observed interval longer than 15 minutes inside their lifetime (largest 375 minutes), so coverage cannot be called complete and the analysis is now `UNVERIFIED` / `DEGRADED` with an explicit warning instead of `VERIFIED` / `COMPLETED` with none.

**Remaining limitations.** No authoritative broker or session calendar exists in the project, so an observed interval cannot be classified as a market closure or as data loss; `expected_market_coverage` is `UNKNOWN` by design. The dataset's `+00:00` label is not provably the broker's session clock.

---

## B. Root causes

### B.1 The outcome function had no spacing branch

`src/xauusd_bot/systems/advanced_analysis.py`, `_verification_outcome`:

```python
if meta.get("source_hash_verified"):
    return "VERIFIED"
return "UNVERIFIED"
```

`_calculate_excursions` produced `UNVERIFIED_M15_BAR_SPACING` and
`INSUFFICIENT_BARS_TO_VERIFY_SPACING` as its own `status`, but neither value was
recognised here. Both fell through the final two lines: `source_hash_verified`
was `True`, so the outcome was `VERIFIED`.

### B.2 The spacing gate was a single boolean

The same function decided:

```python
"status": "COMPLETED" if (bid_ask_bars or single_price_bars) and consecutive_m15_pairs else spacing_status
```

so one adjacent 15-minute pair anywhere in the scanned window made the whole
measurement `COMPLETED`, while `spacing_status = "VERIFIED_M15_SPACING"` was
assigned from that same single number. No interval count, gap count, gap
duration or per-trade continuity existed.

### B.3 The scan was truncated

`if bar_open > max_exit: break` stopped the feed at the last trade's exit. Any
dataset detail after that bar was invisible to the spacing verdict, and for a run
whose final trade closed early the verdict could be decided by only a handful of
bars. The spacing verdict describes the dataset's grid, so it must not depend on
the trade window.

### B.4 The UI could not see the difference

`_DEGRADING_EXCURSION_OUTCOMES` listed `FAILED`, `ERROR`, `SOURCE_UNSUPPORTED`,
`NOT_AVAILABLE` and `NOT_REQUESTED` but not `UNVERIFIED`, and
`analysis_warnings` described every degrading outcome as "MAE/MFE not measured" —
false for a result whose values were computed from partially observed candles.

### B.5 Reproduction

Deterministic probes against the **pre-fix** code (2 adjacent bars / 1 hour trade,
3 hourly bars, 1 bar) produced `VERIFIED` with 1, 0 and 0 measurements
respectively. Against the **current** code the same probes produce
`UNVERIFIED` (`SINGLE_ELIGIBLE_BAR`/`UNKNOWN` coverage),
`UNVERIFIED_M15_BAR_SPACING` and `INSUFFICIENT_BARS_TO_VERIFY_SPACING`. See §I.

---

## C. Source integrity

**File identity.** `data/XAUUSD_15m.csv`, 68,764,811 bytes,
SHA-256 `746e5cf2a649a5c4acd11928dc5a65cf715d04510d2f7f2fe35f16469730e649`,
identical to the run's recorded provenance
(`source_hash_match_status = MATCH`, `source_unchanged_during_analysis = True`).
The file is re-hashed after the scan; a change during measurement nulls every
value.

**Parsing and normalisation.** `+00:00`, `Z` and naive timestamps are parsed by
`_utc_naive`; offset-aware values are converted to UTC and made naive, naive
values are taken as UTC. A `+03:00` feed is normalised correctly (asserted by a
test). Candle open-time semantics are used consistently: `open_time` is the bar
open, `close_time = open_time + 15m`.

**Validation actually applied on the real file**

| Check | Result |
|---|---|
| Physical lines | 536,068 (1 header + **536,067 data rows**) |
| Parsed timestamps | 536,067 |
| Duplicate / non-increasing pairs | 0 |
| Off-grid rows (`minute % 15`, non-zero seconds) | 0 |
| Incomplete rows / CSV errors | 0 |
| Price basis | 12-column Bid/Ask for all 536,067 rows (0 single-price, 0 unsupported) |
| First / last bar open | 2005-01-02 21:00 / 2026-11-20 21:45 |

`CsvReplayFeed` rejects duplicates, backwards timestamps and off-grid bars; no
record is silently dropped, reordered or repaired. A malformed feed is contained
as `ANALYSIS_ERROR` / `ERROR` and never changes the trading run's outcome.

**Timestamp provenance (limitation, not repaired).** The weekday distribution of
the labels is Mon 105,007 · Tue 106,368 · Wed 106,183 · Thu 106,046 · Fri 97,342 ·
**Sat 1,218** · **Sun 13,903**. A dataset labelled `+00:00` that contains 1,218
Saturday and 13,903 Sunday bars is not a clean Monday–Friday UTC session clock,
so the label is an assertion about the file, not a verified broker time zone.
Timestamp *arithmetic* — and therefore every measurement — is unaffected because
all rows share one consistent clock. No attempt was made to infer the broker
offset, and the analysis does not use wall-clock in any measurement decision.

---

## D. Spacing and temporal coverage

### D.1 Exact definitions

| Metric | Definition |
|---|---|
| `bars_scanned` | Complete completed candles yielded by `CsvReplayFeed` over the **whole feed** |
| `intervals_observed` | `bars_scanned - 1` adjacent scanned pairs |
| `intervals_exactly_15_minutes` | pairs whose difference is exactly `BAR_INTERVAL` (900 s) |
| `intervals_longer_than_15_minutes` | pairs with a difference > 900 s |
| `intervals_shorter_than_15_minutes` | pairs with a difference < 900 s (duplicates/backwards are rejected before this) |
| `off_grid_intervals` | pairs whose difference is not a whole multiple of 900 s |
| `observed_gap_count` / `observed_gap_minutes` | number of >15-minute pairs, and their duration distribution in minutes |
| `largest_observed_interval_minutes` | largest single adjacent-pair difference |
| `nominal_wall_clock_slots` (per trade) | 15-minute slots on the UTC quarter-hour grid fully inside `(entry, exit]` — **nominal slots, not expected tradable candles** |
| `unobserved_nominal_slots` | `max(0, nominal_wall_clock_slots - eligible_m15_bars)` |
| `eligible_m15_bars` | complete M15 candles fully inside `(entry, exit]`, entry and exit bars excluded |
| `eligible_adjacent_m15_pairs` / `eligible_non_m15_intervals` | intervals between eligible candles that are / are not exactly 15 minutes |

The words *missing candle*, *data loss* and *market closure* are **not used** as
synonyms and none of them appears in the artifact. An interval longer than
15 minutes proves only that two observed candles are 15+ minutes apart.

### D.2 Dataset-level spacing (real run)

| Quantity | Value |
|---|---|
| `bars_scanned` | 536,067 |
| `intervals_observed` | 536,066 |
| `intervals_exactly_15_minutes` | 531,427 |
| `intervals_shorter_than_15_minutes` | 0 |
| `intervals_longer_than_15_minutes` | **4,639** |
| `off_grid_intervals` | 0 |
| `largest_observed_interval_minutes` | 4,590 |
| Distinct gap durations | 85 |
| `m15_spacing.status` | `VERIFIED_M15_SPACING` |

Identity: 531,427 + 0 + 4,639 = 536,066 = `intervals_observed`.

Observed-interval distribution (exact bucket rules: `<45`, `45 ≤ x < 240`,
`240 ≤ x < 1440`, `1440 ≤ x ≤ 4320`, `> 4320`, all in minutes):

| Bucket | Count |
|---|---|
| 15–45 min | 258 |
| 45 min – 4 h | 3,162 |
| 4 h – 24 h | 67 |
| 24 h – 72 h | 1,125 |
| > 72 h | 27 |
| **Total** | **4,639** |

### D.3 Trade-level coverage (real run, all 1,040 closed trades)

| Category | Count |
|---|---|
| Total closed trades | 1,040 |
| No eligible M15 bar (`NO_ELIGIBLE_BARS`) | 211 |
| Exactly one eligible bar (`SINGLE_ELIGIBLE_BAR`) | 66 |
| Two or more eligible bars | 763 |
| Measured (`mae_price` not null) | **829** |
| Measured, no observed internal interval > 15 min | 816 |
| Measured, ≥ 1 observed internal interval > 15 min (`OBSERVED_GAPS`) | **13** |
| Measured with `unobserved_nominal_slots > 0` | **14** |
| Fully covered nominal slots (`unobserved_nominal_slots == 0`) | 1,026 |
| Unobserved nominal slots across those 14 trades | **236** |
| Largest observed internal interval | 375 min |
| `temporal_coverage.status` | `INCOMPLETE` |
| `expected_market_coverage` | `UNKNOWN` |

Identity: 211 + 66 + 763 = 1,040 and 750 `OBSERVED_CONTINUOUS` + 13
`OBSERVED_GAPS` + 66 `SINGLE_ELIGIBLE_BAR` + 211 `NO_ELIGIBLE_BARS` = 1,040.

### D.4 The 13 measured trades with an observed internal interval

Every one of the 13 intervals starts on a **Monday** between 15:15 and 18:15 and
ends by 23:00, except `2005-02-22` (Tuesday, 20:45 → 21:15, 30 min):

| First bar before interval | Bar after | Minutes | Date |
|---|---|---|---|
| 2005-02-22 20:45 | 21:15 | 30 | Tue |
| 2013-01-21 17:00 | 23:00 | 360 | Mon |
| 2014-01-20 16:45 | 23:00 | 375 | Mon |
| 2014-11-03 15:15 | 16:15 | 60 | Mon |
| 2015-05-25 17:00 | 22:00 | 300 | Mon |
| 2015-09-07 17:00 | 22:00 | 300 | Mon |
| 2016-05-30 17:00 | 22:00 | 300 | Mon |
| 2018-02-19 18:15 | 23:00 | 285 | Mon |
| 2019-02-18 17:45 | 23:00 | 315 | Mon |
| 2019-05-27 16:45 | 22:00 | 315 | Mon |
| 2021-07-05 16:45 | 22:00 | 315 | Mon |
| 2022-01-17 17:45 | 23:00 | 315 | Mon |
| 2024-05-27 18:15 | 22:00 | 225 | Mon |

**What can be established:** all 13 are short, single, interior intervals that
begin on a Monday afternoon/evening UTC and end that same evening. Ten of the 13
dates are US federal holidays under the standard rules (MLK, Presidents',
Memorial, Labor Day), one more is the observed Independence Day (2021-07-05);
`2014-11-03` and `2005-02-22` are not holidays.

**What cannot be established:** whether gold trading was actually closed. A
Monday-evening pattern *consistent with* holiday early closes is not a calendar,
and the project's only calendar (`session_calendar.py`) is explicitly
`SIMULATED / NOT VERIFIED AGAINST A REAL BROKER`, while `scripts/dataset_closures.py`
derives closures from this same dataset and is therefore circular evidence. The
analysis consequently reports the interval as unobserved and the expected
availability as `UNKNOWN`; no closure, holiday or data-loss classification is
applied, and none is emitted in the artifact.

---

## E. Numerical reconciliation

### E.1 Discrepancy A — bars, pairs and gaps

| Figure in the previous audit | Recomputed | Explanation |
|---|---|---|
| 536,068 source bars | **536,067 data rows** (+1 header = 536,068 physical lines) | The earlier figure counted the CSV header line |
| 535,616 bars scanned | 535,616 | Exactly the rows with `open ≤` the last trade's exit (2026-11-16 01:00). The scan is **no longer truncated**; `bars_scanned = 536,067` |
| — | 451 bars after the cut | 536,067 − 535,616 = 451 |
| 530,980 adjacent 15-minute pairs | 530,980 | Unchanged; it is the truncated-window count |
| 4,636 non-adjacent pairs (one section) | **4,635** | Off by one in the earlier section; the exact value is 4,635 |
| 4,639 gaps longer than 15 minutes (another section) | **4,639** | Whole-file count: 4,635 (inside the cut) + 4 (after it) = 4,639 |

Arithmetic identities:

- Truncated window: 530,980 + 4,635 = **535,615** = 535,616 − 1. ✔
- Whole file: 531,427 + 4,639 = **536,066** = 536,067 − 1. ✔
- 4,635 + 4 = 4,639 and 451 + 535,616 = 536,067. ✔

The two `4,636`/`4,639` figures in the previous report were therefore different
windows of the same file, and the `4,636` value itself was one too high.

**Gap-bucket split.** The earlier report gave 324 / 3,096 / 67 / 1,125 / 27; this
run gives 258 / 3,162 / 67 / 1,125 / 27 — both summing to 4,639. The difference is
exactly 66 gaps in both shifted buckets, and the file contains exactly **66 gaps of
45 minutes**, which the earlier split counted in `15–45` while the definition here
(`x < 45`) counts in `45 min – 4 h`. Reconciles exactly: 258 + 66 = 324,
3,162 − 66 = 3,096.

### E.2 Discrepancy B — trade-coverage denominators

| Figure | Recomputed | Explanation |
|---|---|---|
| 1,026 / 1,040 lifetimes fully covered | **1,026 / 1,040** | `unobserved_nominal_slots == 0`; 1,040 − 14 = 1,026 ✔ |
| 815 / 829 measured trades fully covered | **816 by observed continuity**; 815 by nominal slots | 829 − 13 (observed interior interval) = 816; 829 − 14 (any unobserved nominal slot) = 815 ✔ |
| 211 unmeasured trades | **211** | 1,040 − 829 = 211; all are `NO_ELIGIBLE_BARS` |
| 14 trades / 236 slots | **14 trades / 236 slots** | Sum of `unobserved_nominal_slots` over those 14 trades = 236 ✔ |

The one-trade difference between 816 and 815 is
`2014-09/2014-W41|CONFLUENCE|…` (2014-10-13 09:00 → 20:45, 32 eligible bars, 46
nominal slots, 14 unobserved): its unobserved slots lie outside the span between
its first and last observed candle, so it has **no interior interval** but is not
fully covered by nominal slots. Both statements are now published separately:
`trades_observed_continuous` (816 incl. single-bar trades ⇒ 750 truly continuous)
and `trades_with_unobserved_nominal_slots` (14).

No unexplained count discrepancy remains: every remaining difference above is
attributed to a stated definition, a stated window, or the CSV header line.

---

## F. MAE/MFE effects

| Question | Result |
|---|---|
| Per-trade `mae_price` / `mfe_price` / `complete_m15_bars` changes vs the stored artifact | **0 of 1,040 rows** |
| Financial totals changed | **No** (see §J) |
| Trades whose measurement is now labelled partial | 13 (`OBSERVED_GAPS`) |
| Trades whose measurement is labelled single-bar / unknown coverage | 66 |
| Trades unmeasured | 211 (unchanged; `null`, never `0`) |
| Values discarded because of the new verdict | **None** — the fix preserves every computed number |

The previously reported values were *not arithmetically wrong*; the problem was
reporting. The historical artifact claimed `verification_outcome = VERIFIED`,
`status = COMPLETED` and no warnings while 13 measured trades had an unobserved
interior interval of 30–375 minutes and 66 more rested on a single candle. Those
values are lower bounds over the observed candles and are now labelled as such:
`MAE/MFE were calculated from the observed M15 candles, but temporal coverage is
incomplete … The values are a lower bound over the observed candles, not a
verified complete-lifetime measurement`.

Calculation rules are untouched: BUY uses Bid high/low, SELL uses Ask high/low,
only complete M15 candles fully inside `(entry, exit]`, entry bar excluded even
when `bar_open == entry`, exit bar excluded when it closes after the exit, no
generic OHLC fallback, no future candle, no fabricated or zero-substituted value.

---

## G. Verification semantics

### G.1 `verification_outcome` (`excursion_analysis.verification_outcome`)

| Outcome | Producer / trigger | Hash | Timestamp / spacing | Coverage | Measurement | CLI | Web UI | Warning | Misleading? |
|---|---|---|---|---|---|---|---|---|---|
| `VERIFIED` | `_verification_semantics` | match, re-hash unchanged | `VERIFIED_M15_SPACING` **and** block present | `COMPLETE` for every measured trade | values published | `0` | `COMPLETED` | none | No — requires all three conditions |
| `UNVERIFIED` | spacing/coverage branch | match | `UNVERIFIED_M15_BAR_SPACING`, `INSUFFICIENT_BARS_TO_VERIFY_SPACING`, or spacing evidence missing | — | withheld (spacing) or published with limitation (coverage) | `0` + stderr notice | `DEGRADED` | names the limitation | No — explicitly unverified |
| `FAILED` | hash mismatch, change during analysis, missing file | mismatch / missing / changed | n/a | n/a | all null | `4` | `DEGRADED` | names the cause | No |
| `ERROR` | contained analysis error | unreadable | n/a | n/a | all null | `5` | `DEGRADED` | names the cause | No |
| `SOURCE_UNSUPPORTED` | header lacks Bid or Ask | verified | n/a | n/a | all null | `0` | `DEGRADED` | names the missing side | No |
| `NOT_REQUESTED` | run records no dataset SHA-256 | absent | n/a | n/a | all null | `0` | `DEGRADED` | `NOT_REQUESTED` | No |
| `NOT_AVAILABLE` | no closed trade / no dataset supplied / file missing | n/a | n/a | n/a | all null | `0` (or `4` for a missing file) | `DEGRADED` | `NOT_AVAILABLE` | No |

### G.2 `m15_spacing.status` (observed grid only)

| Value | Condition | Effect |
|---|---|---|
| `VERIFIED_M15_SPACING` | ≥ 2 candles, ≥ 1 exactly-15-minute pair, 0 shorter intervals, 0 off-grid steps | Grid may be claimed; long intervals still counted |
| `UNVERIFIED_M15_BAR_SPACING` | Candles observed but the grid is not 15-minute | Measurements withheld (`null`) |
| `INSUFFICIENT_BARS_TO_VERIFY_SPACING` | Fewer than 2 candles | Measurements withheld (`null`) |

### G.3 `temporal_coverage` (observed coverage of measured trades)

| Per-trade value | Condition |
|---|---|
| `OBSERVED_CONTINUOUS` | ≥ 2 eligible candles and every interval between them is exactly 15 min |
| `OBSERVED_GAPS` | ≥ 2 eligible candles and ≥ 1 interval between them is not 15 min |
| `SINGLE_ELIGIBLE_BAR` | Exactly 1 eligible candle — no interval observable |
| `NO_ELIGIBLE_BARS` | No eligible candle |

| Aggregate value | Condition | Consequence |
|---|---|---|
| `COMPLETE` | No measured trade has `OBSERVED_GAPS` or `SINGLE_ELIGIBLE_BAR` (vacuous when nothing was measured) | Compatible with `VERIFIED` |
| `UNKNOWN` | Some measured trade has a single eligible candle | Forces `UNVERIFIED` |
| `INCOMPLETE` | Some measured trade has an observed interior interval > 15 min | Forces `UNVERIFIED` |

`expected_market_coverage` is always `UNKNOWN` with a stated basis. Source
invalidity (Event Ledger) is never conflated with incomplete temporal coverage:
`classify_analysis_status` returns `INVALID` before it looks at the excursion
outcome.

---

## H. Code changes

| File | Purpose |
|---|---|
| `src/xauusd_bot/systems/advanced_analysis.py` | `ANALYSIS_SCHEMA_VERSION = 2`; new spacing/coverage constants; `_verification_semantics` + narrow `_verification_outcome`; `_verification_warnings`; `_nominal_wall_clock_slots`; `_temporal_coverage_status`; `_attach_coverage`; `_temporal_coverage_summary`; whole-feed scan; `m15_spacing` + `temporal_coverage` blocks; per-trade coverage fields; coverage/limitation documentation in `limitations` |
| `src/xauusd_bot/webui/runner.py` | `UNVERIFIED` added to `_DEGRADING_EXCURSION_OUTCOMES`; `analysis_warnings` uses the analyzer's `verification_warnings` ("measured but unverified" instead of "not measured") |
| `src/xauusd_bot/systems/analysis_cli.py` | `_degradation_notices`; an `UNVERIFIED` report prints a stderr notice and still exits `0`; module docstring documents the degraded-verification contract |
| `docs/ADVANCED_TRADE_ANALYSIS_PHASE2.md` | New *M15 spacing, temporal coverage and verification outcome* section; outcome/spacing/coverage tables; schema-version history; exit-code clarification |
| `docs/WEB_UI.md` | `COMPLETED`/`DEGRADED` redefined for verified vs unverified measurement |
| `docs/PIPELINE_ARCHITECTURE_V2_IMPLEMENTED.md` | Four-fact verification model and the unchanged exit-code contract |
| `README.md` | Same summary at the project entry point |
| `tests/test_phase2_2_m15_integrity.py` | **New** — 40 regression tests (§I) |
| `tests/test_webui_runner.py` | Schema assertion updated to `ANALYSIS_SCHEMA_VERSION == 2` (deliberate; the artifact version changed) |

No trading module, dataset, configuration, state file, run artifact or Event
Ledger producer was touched.

---

## I. Tests

**Baseline (recorded before any edit):** `664 passed, 0 failed, 0 skipped, 0 errors`.
**Final:** `704 collected, 704 passed, 0 failed, 0 skipped, 0 errors, exit 0`, 17.71 s.

```
PYTHONDONTWRITEBYTECODE=1 ./.venv/Scripts/python.exe -m pytest -p no:cacheprovider \
  -o addopts="" --basetemp="%TEMP%/p22impl/btfull" -q
→ 704 passed in 17.71s   (exit 0)
```

New module: `tests/test_phase2_2_m15_integrity.py` — 40 tests, `0.62 s`, all passing.
They exercise the production scan, the outcome helper, the UI classifier, the
warning generator and the CLI; none asserts a bare constant except the single
export check noted below.

| # | Case | Test |
|---|---|---|
| 1 | Empty source (header only) | `test_header_only_source_cannot_provide_an_m15_grid` |
| 2 | One M15 bar | `test_one_m15_bar_cannot_verify_spacing` |
| 3 | Two adjacent M15 bars | `test_two_adjacent_m15_bars_verify_the_grid_but_not_coverage` |
| 4 | Fully consecutive M15 | `test_fully_consecutive_m15_bars_are_verified` |
| 5 | Three hourly bars | `test_three_hourly_bars_are_not_verified` |
| 6 | Mixed consecutive/gapped | `test_mixed_consecutive_and_gapped_bars_keep_the_grid_verdict_and_count_gaps` |
| 7–10 | Duplicate / out-of-order / off-grid / invalid timestamp | `test_malformed_source_is_a_contained_analysis_error` (4 params) |
| 11–13 | Offset-aware, naive, non-UTC offset | `test_offset_aware_and_naive_timestamps_produce_the_same_grid`, `test_a_non_utc_offset_is_normalised_to_utc` |
| 14–15 | One / multiple unobserved intervals | `test_one_unobserved_interval_inside_the_lifetime_is_reported_not_hidden`, `test_multiple_unobserved_intervals_are_counted_individually` |
| 16–17 | Long internal gap; gap outside the lifetime | `test_a_long_internal_gap_keeps_the_measurement_and_marks_it_partial`, `test_a_gap_outside_the_trade_lifetime_does_not_degrade_the_measurement` |
| 18–21 | Weekend-scale, multi-day, unknown classification | `test_a_weekend_scale_gap_is_an_unobserved_interval_not_a_missing_candle`, `test_a_multi_day_gap_is_classified_as_unknown_coverage` |
| 22–24 | No / one / consecutive eligible candles | `test_no_eligible_candle_…`, `test_a_single_eligible_candle_leaves_coverage_unknown`, `test_consecutive_eligible_candles_are_complete_coverage` |
| 25–26 | Calculable with known gap; unknown expected coverage | covered by 14/18/21 + `expected_market_coverage == UNKNOWN` assertions |
| 27–28 | Entry / exit candle exclusion | `test_entry_bar_is_excluded_even_when_entry_equals_bar_open`, `test_exit_bar_is_excluded_when_it_ends_after_the_exit` |
| 29–30 | BUY Bid, SELL Ask | `test_buy_uses_bid_and_sell_uses_ask` |
| 31–32 | Hash mismatch; source changed during measurement | `test_source_hash_mismatch_is_a_failed_verification`, `test_a_source_that_changes_during_measurement_invalidates_every_value` |
| 33–34 | False-VERIFIED regression; unverified spacing outcome | `test_three_hourly_bars_are_not_verified`, `test_one_m15_bar_cannot_verify_spacing` |
| 35 | Unverified → Web UI status | `test_unverified_spacing_is_degraded_in_the_web_ui` |
| 36 | Warning generation | `test_incomplete_coverage_warns_without_claiming_the_values_are_absent`, `test_analysis_warnings_are_empty_only_for_a_verified_analysis` |
| 37 | Invalid ledger precedence | `test_an_invalid_ledger_outranks_unverified_coverage` |
| 38 | Run status unchanged | `test_the_trading_run_status_is_never_derived_from_the_analysis` |
| 39 | CLI exit codes | `test_cli_exits_zero_and_prints_a_notice_for_unverified_coverage`, `…_spacing_failure_still_exits_zero`, `…_source_mismatch_keeps_exit_code_four`, `…_invalid_ledger_keeps_exit_code_three` |
| 40 | Historical artifacts readable | `test_a_historical_document_without_the_new_fields_remains_readable`, `test_a_new_document_states_its_schema_version` |

Additional unit checks: `_nominal_wall_clock_slots` (quarter-hour grid, entry on
grid, zero-length window) and `_verification_outcome` / `_verification_semantics`
precedence. No existing test was weakened; the only edited assertion is the
document-schema version, which the implementation intentionally raises.

Other checks: `py_compile` on all changed Python modules and the new test module →
OK. No JavaScript changed, so `node --check` was not applicable. No packaging
files changed, so no wheel build was required.

---

## J. Real-run validation — `20261201T185244Z-3dd83917`

Command (writes only to `%TEMP%`; the run directory is never written):

```
xauusd-analyze-run web_runs/20261201T185244Z-3dd83917 \
  --output %TEMP%/p22impl/out/real_analysis_v2.json
→ exit 0
```

| Value | Historical artifact | Phase 2.2 | Status |
|---|---|---|---|
| `schema_version` | absent | `2` | new (expected) |
| `run_status` | `COMPLETED` | `COMPLETED` | identical |
| Event Ledger | 43,223 events, `VALID_COMPLETED` | 43,223, `VALID_COMPLETED` | identical |
| Dataset hash | `746e5cf2…30e649` | same, `MATCH`, unchanged | identical |
| Data rows | 536,067 | 536,067 | identical |
| `verification_outcome` | `VERIFIED` | **`UNVERIFIED`** | **corrected** |
| `verification_reason_code` | n/a | `TEMPORAL_COVERAGE_INCOMPLETE` | new |
| `excursion_analysis.status` | `COMPLETED` | `COMPLETED` | identical |
| `m15_spacing.status` | `VERIFIED_M15_SPACING` (from one pair) | `VERIFIED_M15_SPACING` (from full interval accounting) | same value, new basis |
| Interval counts | not published | 536,066 = 531,427 + 4,639 | new |
| Measured / unmeasured | 829 / 211 | **829 / 211** | identical |
| Per-trade MAE/MFE, bar counts | — | **0 differences in 1,040 rows** | identical |
| `temporal_coverage.status` | absent | `INCOMPLETE` (13 of 829) | new |
| Gross profit / gross loss | 2186.592 / 2819.075 | **2186.592 / 2819.075** | identical |
| Profit factor / net P&L | 0.775642 / −632.483 | **0.775642 / −632.483** | identical |
| Wins / losses / trades | 429 / 611 / 1,040 | **429 / 611 / 1,040** | identical |
| Web UI block status | `COMPLETED` | **`DEGRADED`** | **corrected** |
| Web UI warnings | `[]` | one precise coverage warning | **corrected** |

The Web UI block (computed from the new document):

```json
{"status": "DEGRADED", "filename": "trade_analysis.json",
 "analysis_version": "advanced_trade_analysis_v1", "strategy_feedback_enabled": false,
 "partial_run": false, "ledger_integrity_status": "VALID_COMPLETED", "ledger_valid": true,
 "warnings": ["MAE/MFE were calculated from the observed M15 candles, but temporal coverage
   is incomplete: 13 of 829 measured trades contain an observed interval longer than 15
   minutes (largest 375 minutes). The values are a lower bound over the observed candles,
   not a verified complete-lifetime measurement; the intervals cannot be classified as
   market closures or data loss without an authoritative broker calendar."],
 "error": null}
```

---

## K. Compatibility

- **Schema.** `schema_version` `1` → `2`. Every addition is additive; version-1
  readers find every key they used unchanged, and version-2 readers treat the new
  keys as optional. `bars_scanned_through_last_trade` is retained as a deprecated
  alias of `bars_scanned`.
- **Historical artifacts.** `web_runs/20261201T185244Z-3dd83917/trade_analysis.json`,
  its root-level copy, `report.json`, `meta.json`, `events.jsonl`, `trades.csv`,
  `equity.csv` and every other run directory are byte-identical (proved by hash).
  No artifact was regenerated, migrated or rewritten.
- **CLI.** Exit codes unchanged: `0` success (now also for `UNVERIFIED`, with a
  stderr notice), `2` invalid input, `3` ledger integrity, `4` source
  verification, `5` analysis failure. `--output` still refuses to overwrite.
- **Web UI.** Same routes and allowlist; the status badge and warnings now reflect
  the true verdict. No front-end code changed: the UI already renders
  `DEGRADED` and its warnings from the run summary.
- **Per-trade JSON.** Adds `eligible_m15_bars`, `eligible_adjacent_m15_pairs`,
  `eligible_non_m15_intervals`, `largest_internal_interval_minutes`,
  `temporal_coverage_status`, `nominal_wall_clock_slots`,
  `unobserved_nominal_slots`, `expected_market_coverage`.

---

## L. Integrity

**Backup.** `E:\Trading bot\_backups\Trading-Bot-V2-Phase2-2-Pre-Remediation-20261202-170115`
— full copy including `.venv`, source, tests, docs, config, datasets, state,
logs, reports and all 1,040-trade run artifacts, plus `SHA256SUMS.txt` for 3,519
files, verified with `sha256sum -c` → `MANIFEST_VERIFIED_OK`. Previous backups
were not modified.

**Inventory before → after**

| | Before | After |
|---|---|---|
| Files in project | 3,519 | 3,520 (+ this report ⇒ 3,521) |
| Added | — | `tests/test_phase2_2_m15_integrity.py`, `reports/PHASE2_2_M15_INTEGRITY_REMEDIATION_REPORT.md` |
| Removed | — | **0** |
| Modified | — | 8, all in §H |

Byte-identical before/after (hash-verified, not merely unchanged by intention):
`data/XAUUSD_15m.csv` (`746e5cf2…`), `config/default.yaml` (`4e2ef201…`),
`state/*`, all `web_runs/*` artifacts, `diagnostics/*`, `webui.log`,
`webui_run.log`, `report.json`/`meta.json`/`events.jsonl` of the run, the root
diagnostic copy of `trade_analysis.json`, `.venv/**`, and every protected
trading module (`strategy.py`, `confluence.py`, `eligibility.py`, `orders.py`,
`broker.py`, `state.py`, `levels.py`, `risk.py`, `session_calendar.py`,
`streaming.py`).

**Changed-file hashes (new)**

| File | SHA-256 |
|---|---|
| `advanced_analysis.py` | `104f48c0f5e31b5440c60dfef7b6ced4b658b7ca3355240bf17a070ae05d3d56` |
| `analysis_cli.py` | `86e0eef42eaf30f42ebf1c8de92e23fc3352d87dc24bfbe6f444bb076214a254` |
| `webui/runner.py` | `a5c754468613b0e9214bf524345e511b30a4f7ae5d68fecc6d87ec998e30e69e` |
| `tests/test_phase2_2_m15_integrity.py` | `660a87d56af0fab13133a7156aefb5045f87eb4169847b5a57e836e1ed647b7f` |
| `docs/ADVANCED_TRADE_ANALYSIS_PHASE2.md` | `6805c6a39561aba1de4bc6d300001a0bc80b4c07ecdc955b22cb7e24cadfa9a5` |
| `docs/WEB_UI.md` | `b9ce88ab9787f15b5393f6b434ab05173276d03e27b63c846c208236f8e47e0f` |
| `docs/PIPELINE_ARCHITECTURE_V2_IMPLEMENTED.md` | `3e20f283ac5c45861c2d91e69799a8ecc029fddfe180c9d40d4a6ca32f0cbe07` |
| `README.md` | `65dba8d1b8d9fa920ad62e5a8c1ad64035ef97587f59ffadb3b1fe16ec031493` |
| `tests/test_webui_runner.py` | `f217277d01ea21af5dc58d56127ddb910f7bb8988aaeca37c91897451e13189a` |

Three `__pycache__/*.pyc` files were transiently rewritten by a compile check and
restored byte-for-byte from the backup, so no pre-existing file was removed.
`strategy_feedback_enabled` remains `false`; the analysis stays read-only and
downstream of trading.

---

## M. Remaining limitations

1. **No authoritative market calendar.** Whether an observed interval was a
   closure, a holiday or missing data cannot be decided from the project. The
   Monday-evening, holiday-adjacent pattern of the 13 intervals is an observation
   about this dataset, not evidence, and no classification is applied.
   `expected_market_coverage` and `m15_spacing.expected_market_availability` are
   `UNKNOWN`.
2. **The `+00:00` label is not a verified broker clock.** 1,218 Saturday and
   13,903 Sunday bars mean the file's clock is not a plain Monday–Friday UTC
   session clock. Timestamp arithmetic and all measurements are consistent
   because one clock is used throughout; no broker offset is inferred.
3. **Coverage is observed coverage.** "Complete" means no interval longer than
   15 minutes was observed between eligible candles — not that every tradable
   candle existed.
4. **Single-candle trades stay `UNKNOWN`.** 66 measured trades rest on one candle;
   their MAE/MFE is a lower bound and cannot be interval-verified.
5. **The stored artifact is historical.** `report.json` and
   `trade_analysis.json` of `20261201T185244Z-3dd83917` still say `COMPLETED`;
   only a newly generated artifact carries the corrected verdict. This is
   intentional and required by the preservation rules.
6. **Web UI not exercised live.** No server was running (`netstat` shows no
   listener on `127.0.0.1:8765`), so the badge and warning were verified through
   `classify_analysis_status` / `analysis_block` and the API-level tests, not by
   loading the page in a browser.
7. **MAE/MFE remain M15 OHLC estimates.** Tick order, queue position, latency and
   real fills are still out of reach.

---

## N. Web UI restart instructions (manual; not performed)

No service is currently listening on `127.0.0.1:8765`, and none was started,
stopped or restarted by this mission.

```bash
cd "E:/Trading bot/Trading-Bot-V2-Phase2-Advanced-Trade-Analysis"

# 1. Confirm the port is free (should print nothing)
netstat -ano | grep LISTENING | grep ":8765"

# 2. Start the server on the loopback interface
PYTHONDONTWRITEBYTECODE=1 ./.venv/Scripts/python.exe -m xauusd_bot.webui \
  --host 127.0.0.1 --port 8765 --project-root .

# 3. Open http://127.0.0.1:8765/
```

Existing runs keep their stored artifacts; to see the new verdict for an old run,
generate a fresh artifact outside the run directory:

```bash
PYTHONDONTWRITEBYTECODE=1 ./.venv/Scripts/python.exe -m xauusd_bot.systems.analysis_cli \
  web_runs/20261201T185244Z-3dd83917 --output "%TEMP%/real_analysis_v2.json"
```

Run `xauusd-analyze-run --help` for the full option list; the command never
overwrites an existing file and never writes into `web_runs/`.
