# Phase 2.1 — Audit Findings Remediation Report

Milestone: **Phase 2.1 — Audit Findings Remediation**
Project: `E:\Trading bot\Trading-Bot-V2-Phase2-Advanced-Trade-Analysis`
Date: 2026-12-02
Scope: remediation of the findings D-1 … D-7 raised by the independent read-only
acceptance audit of Phase 2 (verdict: *PASS WITH LIMITATIONS*).

---

## A. Executive summary

**Final result: remediation complete for D-1, D-2, D-3, D-4, D-5, D-6 and D-7.
No blockers. No protected file, dataset, configuration, state file, historical
run artifact or Event Ledger record was modified.**

| Finding | Priority | Result |
|---|---|---|
| D-1 — `NOT_AVAILABLE` / `NOT_REQUESTED` did not degrade the analysis status | Medium | **Implemented** (code + 12 regression tests) |
| D-2 — stale `blocker_candidate_counts` field in pipeline docs | Low | **Implemented** (documentation only) |
| D-3 — overstated "never counted in either timeframe table" | Low | **Implemented** (documentation only) |
| D-4 — misleading `mixed run_id` message for a foreign ledger | Low | **Implemented** (code + 3 regression tests) |
| D-5 — historical artifacts can carry older field semantics | Low | **Implemented** (documentation/compatibility only) |
| D-6 — no explicit numeric analysis schema version | Low | **Implemented** (additive `schema_version: 1` + 4 regression tests) |
| D-7 — CLI exit `4` vs Web UI `DEGRADED` vocabulary | Informational | **Implemented** (documentation clarification only) |

Released artefacts changed: two source modules (`webui/runner.py`,
`systems/advanced_analysis.py`), three documents, two existing test modules
(two/one assertions updated to the newly specified contract) and one new test
module. No dependency, packaging, dataset, configuration, state, Web UI asset or
trading module changed.

- Test suite: **664 collected, 664 passed, 0 failed, 0 skipped, 0 errors**
  (baseline 642 + 22 new), exit code `0`.
- Project inventory: 304 → 306 files (2 added — the new test module and this report — 7 modified, **0 removed**).
- 174 protected files re-checked against the verified backup: **0 mismatched**.
- Both stored `trade_analysis.json` artifacts: byte-identical to the backup.

Deferred: nothing in D-1 … D-7 was deferred. Two out-of-scope observations are
listed in section F (spacing-unverified excursion statuses; the live server's
loaded backend version).

---

## B. Finding-by-finding results

### D-1 — Correct `DEGRADED` status classification

**Original issue.** `_DEGRADING_EXCURSION_OUTCOMES` in
`src/xauusd_bot/webui/runner.py` contained only
`{"FAILED", "ERROR", "SOURCE_UNSUPPORTED"}`. A run whose MAE/MFE were **never
requested** (`SOURCE_HASH_NOT_IN_PROVENANCE` → `NOT_REQUESTED`) or **never
attempted** (`UNAVAILABLE` / `NO_CLOSED_TRADES` → `NOT_AVAILABLE`) was therefore
classified `COMPLETED` with an empty warning list, contradicting
`docs/ADVANCED_TRADE_ANALYSIS_PHASE2.md` and `docs/WEB_UI.md`, which state that
an analysis whose MAE/MFE could not be measured is `DEGRADED`.

**Root cause.** The degrade set enumerated verification *failures* only. The two
legitimately-absent outcomes were treated as "nothing wrong", although they also
leave every MAE/MFE value `null`. The warning text
(`f"MAE/MFE {status}"`) additionally named the internal excursion `status`, so
the verification *outcome* was not identifiable.

**Exact implementation change** (`src/xauusd_bot/webui/runner.py`):

1. `_DEGRADING_EXCURSION_OUTCOMES` is now
   `{"FAILED", "ERROR", "SOURCE_UNSUPPORTED", "NOT_AVAILABLE", "NOT_REQUESTED"}`
   with a comment stating what each outcome means and that all of them leave
   MAE/MFE `null`.
2. `classify_analysis_status` is unchanged in structure, so precedence is
   preserved: `written=False`/`error` → `FAILED`/`UNAVAILABLE`; invalid ledger →
   `INVALID` (still outranks `DEGRADED`); `partial_run` or a degrading outcome →
   `DEGRADED`; otherwise `COMPLETED`. Its docstring now states that `COMPLETED`
   requires a valid ledger *and* verified MAE/MFE.
3. `analysis_warnings` now names the outcome:
   `"MAE/MFE not measured (<OUTCOME>: <status>)[: <reason>]"`, so
   `NOT_REQUESTED` (no recorded provenance), `NOT_AVAILABLE` (nothing to
   measure), `SOURCE_UNSUPPORTED` and `FAILED` are distinguishable by an
   operator.

Unchanged by design: the excursion calculation algorithm (`_calculate_excursions`,
`_verification_outcome`, `_trade_stats`), the null-not-zero rule, ledger
validation, and the trading run's own `COMPLETED`/`ABORTED` status (the analysis
status derives only from the artifact).

**Files changed.** `src/xauusd_bot/webui/runner.py`,
`docs/WEB_UI.md` (DEGRADED definition now names the absent-measurement cases).

**Tests added** (`tests/test_phase2_1_remediation.py`, production functions only
— real `AdvancedTradeAnalysisSystem`, real `read_event_ledger`, real
`EventLedgerWriter`, real CSVs in `tmp_path`):

| Scenario | Asserted result |
|---|---|
| Valid ledger + `VERIFIED` measurement (Bid/Ask feed, matching hash) | `COMPLETED`, `warnings == []`, 1 trade measured |
| Valid ledger + `NOT_REQUESTED` (no provenance hash recorded) | `DEGRADED`, warning contains `NOT_REQUESTED`, MAE/MFE `null` (not `0`) |
| Valid ledger + `NOT_AVAILABLE` (no execution feed supplied) | `DEGRADED`, warning contains `NOT_AVAILABLE` |
| Valid ledger + no closed trades (`NO_CLOSED_TRADES` → `NOT_AVAILABLE`) | `DEGRADED`, `per_trade == []`, aggregate `null` |
| Invalid ledger + `NOT_AVAILABLE` | `INVALID` (precedence), warning names `INCOMPLETE` |
| Invalid ledger + hash mismatch (`FAILED`) | `INVALID` (precedence over `DEGRADED`) |
| Aborted / partial run | `DEGRADED`, `partial_run` true, `strategy_feedback_enabled` false |
| Source unsupported (single-price CSV) | `DEGRADED`, warning contains `SOURCE_UNSUPPORTED` |
| Hash verification failure | `DEGRADED`, `ledger_valid` true, warning contains `FAILED` |
| Warning text per outcome (5 parametrised cases) | one warning, names outcome, status and reason |
| `COMPLETED`/`ABORTED`/`FAILED`/`ABANDONED` in `run_status` | analysis status unchanged (never derived from the run status) |

**Verification.** 22/22 new tests pass; the full suite is green. The real stored
run `web_runs/20261201T185244Z-3dd83917` still classifies as `COMPLETED`
(`verification_outcome = VERIFIED`, 829 of 1 040 trades measured, no warnings),
so the fix does not degrade a legitimately complete analysis.

**Existing tests touched (2 assertions, no assertions weakened).**
`tests/test_webui_runner.py` and `tests/test_webui_api.py` used a fake engine
that records no execution-dataset SHA-256, i.e. `NOT_REQUESTED`; they asserted the
old, defective `COMPLETED`. Both now assert `DEGRADED` **plus** the warning text,
while still asserting the trading run itself is `COMPLETED`
(`test_completed_run_without_recorded_source_provenance_is_degraded`). The runner
test additionally asserts the freshly written artifact carries
`schema_version == 1`.

### D-2 — Correct stale documentation field

**Original issue.** `docs/PIPELINE_ARCHITECTURE_V2_IMPLEMENTED.md` still listed
`blocker_candidate_counts`, a name the current schema does not emit.

**Root cause.** The Phase 2 remediation renamed the field to
`rejections.cause_counts` (and kept `blocker_counts` as the blockers-only view);
this one documentation sentence was missed.

**Change.** The sentence now reads: rule validity codes "kept separate from
rejected-candidate causes (`rejections.cause_counts`, with `blocker_counts` as
the blockers-only view)". Confirmed against production code
(`rejection_analysis["rejections"]["cause_counts"]`, `["blocker_counts"]`,
`rule_validity_counts`, `rule_validity_by_eligibility`); the two neighbouring
field names were the only related stale references and were already correct.
No deprecated field was reintroduced into the implementation.

**Files changed.** `docs/PIPELINE_ARCHITECTURE_V2_IMPLEMENTED.md`.
Verification: the identifier no longer appears in `docs/`, `src/**/*.py` or
`tests/`. The two remaining matches are the historical
`reports/PHASE2_REMEDIATION_REPORT_20261201-231540.md` (a record of that earlier
change, correctly left as history) and a string inside the pre-existing
`.pyc` cache noted in section D.

### D-3 — Correct legacy attribution documentation

**Original issue.** `docs/ADVANCED_TRADE_ANALYSIS_PHASE2.md` claimed "an
unattributed candidate is never counted in either timeframe table", which is
false for a partially resolved legacy candidate.

**Root cause.** The implementation attributes each resolvable `line_id`
independently and only then records unresolved identifiers. A legacy candidate
with one resolvable and one unresolvable ID is therefore counted in the resolved
line's table *and* listed as unattributed; the documentation described only the
fully-unresolvable case.

**Verified implementation behaviour** (`analyze`, attribution loop):
`counts["modern_candidate_fields"]` for candidates with `candidate.monthly/weekly`;
`counts["legacy_line_ids"]` when at least one ID resolves;
`counts["kind_fallback"]` for a single-line `STANDALONE_*` resolved from its kind;
`counts["unattributed"]` (and an entry in `attribution.unattributed`) when any ID
remains unresolved **or** nothing resolved. A partially resolved candidate
therefore increments both `legacy_line_ids`/`kind_fallback` **and** `unattributed`.
A `line_id` published under two timeframes is treated as unresolved.

**Change.** The paragraph was replaced by an explicit five-case description:
successfully attributed (modern), successfully attributed (legacy), partially
resolved legacy (counted in its table *and* listed), fully unattributed (not
counted in either table), ambiguous (not counted for that ID, listed with the
conflicting IDs). The resolved-line rule, the "never guess a timeframe" rule and
the "never twice in one table" rule are stated explicitly.

**Files changed.** `docs/ADVANCED_TRADE_ANALYSIS_PHASE2.md`. No attribution code,
line count or historical analysis value changed (both artifacts are
byte-identical, section D).

### D-4 — Correct run-ID mismatch error message

**Original issue.** `read_event_ledger(path, expected_run_id=...)` reported a
ledger belonging to a different run as `mixed run_id 'RUN'`, which describes a
different defect (records inside one ledger disagreeing).

**Root cause.** One branch handled both cases: when `run_id` is seeded from
`expected_run_id`, the very first record already mismatches, and the generic
"mixed" message was emitted.

**Exact implementation change** (`src/xauusd_bot/systems/advanced_analysis.py`,
in the per-record validation loop):

- first record disagrees with the requested run (no earlier record set a run_id)
  → `line 1: ledger run_id '<actual>' does not match the requested run_id '<expected>'`;
- any later record disagrees with the run_id established by earlier records →
  `line N: mixed run_id '<actual>' (earlier records use '<established>')`.

Everything else is preserved: the record is not appended, the loop breaks,
`valid` is false, `integrity_status` stays `CORRUPTED`, no records are returned
to the analyser, and the subsequent "ledger run_id does not match requested run
directory" check is unchanged.

**Files changed.** `src/xauusd_bot/systems/advanced_analysis.py`.

**Tests added** (3): foreign ledger → message names the requested run_id,
contains no "mixed run_id"; genuine mid-ledger mix (record 4 with another run_id)
→ message says "mixed run_id"; matching ledger → valid, no `run_id` error.

**Verified on real data:** reading
`web_runs/20261201T185244Z-3dd83917/events.jsonl` with
`expected_run_id='WRONG-RUN-ID'` produced exactly
`line 1: ledger run_id '20261201T185244Z-3dd83917' does not match the requested run_id 'WRONG-RUN-ID'`
(`valid=False`, `CORRUPTED`); with the correct ID the same ledger is
`VALID_COMPLETED` with all 43 223 events. Validation strength is unchanged.

### D-5 — Historical artifact compatibility

**Original issue.** Previously stored analysis artifacts can carry fields and
financial meanings from the older report semantics, and nothing documented the
distinction.

**Change (documentation and compatibility only).** A new section
*Analysis schema version and historical artifacts* in
`docs/ADVANCED_TRADE_ANALYSIS_PHASE2.md`:

- states that stored `web_runs/<RUN_ID>/trade_analysis.json` files (and exported
  copies such as the root-level `20261201T185244Z-3dd83917-trade_analysis.json`)
  are historical documents, preserved byte-for-byte and never migrated, rewritten
  or made to look current;
- records `trade_summary.gross_profit` possibly using the older before-cost
  meaning (now published as `gross_pnl`), the deprecated
  `rule_reason_counts`/`all_rule_reason_counts`, and possibly missing integrity,
  warning and `schema_version` fields;
- instructs reading such a document together with its run's `report.json`/
  `meta.json`, and generating a current-schema artifact only through the existing
  exclusive-create CLI (`xauusd-analyze-run … --output …`).

**No code change.** No historical artifact was regenerated, overwritten or
deleted; exclusive-create behaviour, the CLI workflow and the run directories are
untouched. Both stored analysis artifacts hash identically to the backup.

### D-6 — Explicit analysis schema version

**Original issue.** The document had no numeric schema version; consumers had to
infer the schema from field presence.

**Compatibility check first.** The analysis document is produced in exactly one
place (`AdvancedTradeAnalysisSystem.analyze`), consumed by
`analysis_block` (which reads named keys only), the CLI writer
(`json.dumps`, no key allowlist) and the Web UI (renders named fields;
`run.artifacts` gate). No consumer enumerates keys or rejects unknown ones; no
`trade_analysis.json` is validated against a schema. Adding a top-level field is
therefore additive and safe.

**Exact implementation change** (`src/xauusd_bot/systems/advanced_analysis.py`):

- new module constant `ANALYSIS_SCHEMA_VERSION = 1`, documented as versioning the
  *document* schema, independent of `analysis_version` (the analysis method
  identifier, unchanged at `advanced_trade_analysis_v1`) and of the Event Ledger's
  `EVENT_SCHEMA_VERSION`;
- `analyze()` now emits `"schema_version": ANALYSIS_SCHEMA_VERSION` as the first
  key of its document, so both report-generation paths (Web UI runner and
  `xauusd-analyze-run` CLI) produce it automatically.

**Version value.** `1`: this is the first explicit document-schema number, and it
matches the current (post-Phase-2-remediation) field set.

**Documented meaning.** `docs/ADVANCED_TRADE_ANALYSIS_PHASE2.md` (report-sections
entry plus the new version section) and `docs/WEB_UI.md` compatibility is
unchanged: the block still exposes only `analysis_version`, so no UI contract
changed.

**Tests added** (4): new documents carry an `int` `schema_version == 1` with
`analysis_version` unchanged; the CLI artifact carries the same value (exit `0`);
the Web UI block still works with a versioned document; a document **without**
`schema_version` (and with a reduced integrity block) remains readable and still
classifies as `COMPLETED`. Historical artifacts are not rewritten, and no
migration framework was created. `tests/test_webui_runner.py` additionally
asserts the runner-written artifact contains `schema_version == 1`.

### D-7 — CLI and Web UI status vocabulary

**Decision.** Documentation clarification; **no code change**. Both contracts are
correct: the exit code is a process contract for automation, the status is a
report classification.

**Change.** `docs/ADVANCED_TRADE_ANALYSIS_PHASE2.md` gained a subsection
*Exit codes versus analysis status* with a table contrasting exit `4`
(provenance-backed source verification failed) with `DEGRADED` (artifact present,
ledger valid, MAE/MFE unusable — verification failed, source unsupported, no
measurement requested, or none possible). It states that `DEGRADED` is broader
than exit `4`, and that neither vocabulary was changed.

**Preserved.** Exit codes `0`, `2`, `3`, `4`, `5`, the lowest-applicable-code
precedence `3 > 4 > 5`, the `O_EXCL` exclusive output creation and the
`_exit_code_for` mapping are untouched (`systems/analysis_cli.py` hash unchanged,
see section D).

---

## C. Test results

Baseline (independent audit, pre-remediation): **642 passed, 0 failed, 0 skipped**.

Targeted runs during implementation (three modules affected: the new test module
plus the two updated ones):

```powershell
PYTHONDONTWRITEBYTECODE=1 .\.venv\Scripts\python.exe -m pytest -p no:cacheprovider -o addopts="" `
  --basetemp=C:/Users/shhra/AppData/Local/Temp/p21/bt1 `
  tests/test_phase2_1_remediation.py tests/test_webui_runner.py tests/test_webui_api.py
```

First run: 107 passed, 2 failed (a test-module import typo and one pre-existing
runner assertion still encoding the old `COMPLETED` behaviour). Both were fixed
at the cause (missing import; expectation updated to the specified
`NOT_REQUESTED → DEGRADED` contract, warning assertions strengthened).

Final full-suite run:

```powershell
cd "E:\Trading bot\Trading-Bot-V2-Phase2-Advanced-Trade-Analysis"
PYTHONDONTWRITEBYTECODE=1 .\.venv\Scripts\python.exe -m pytest -p no:cacheprovider `
  -o addopts="" --basetemp=C:/Users/shhra/AppData/Local/Temp/p21/bt4
```

| Metric | Value |
|---|---|
| collected | **664** |
| passed | **664** |
| failed | **0** |
| skipped | **0** |
| errors | **0** |
| duration | 18.23 s |
| exit code | **0** |

`tests/test_phase2_1_remediation.py` contributes 18 test functions / 22 collected
cases, all exercising production code paths (real ledger writer/reader, real
analyser, real CSVs, real CLI `main`, real `analysis_block`). No existing test was
removed, skipped or weakened; 3 assertions in 2 files were updated because the
remediated contract deliberately changes their expected value (documented in D-1).

Additional checks:

| Check | Command | Result |
|---|---|---|
| Python compilation (no bytecode written) | in-memory `compile()` over all 83 `src/**/*.py` + `tests/**/*.py` | `83 files OK`, exit `0` |
| Import smoke test from an external cwd | `python -c "import xauusd_bot.systems.advanced_analysis / .webui.runner / .systems.analysis_cli"` | OK; `ANALYSIS_SCHEMA_VERSION = 1`; degrade set = `['ERROR','FAILED','NOT_AVAILABLE','NOT_REQUESTED','SOURCE_UNSUPPORTED']`; exit codes `0 2 3 4 5` |
| Real CLI re-analysis of the stored run | `python -m xauusd_bot.systems.analysis_cli web_runs/20261201T185244Z-3dd83917 --output %TEMP%/p21/real_analysis.json` | exit `0`; `schema_version 1` (int); `VERIFIED`; 829/1 040 measured; block `COMPLETED`, warnings `[]`; `gp 2186.592 / gl 2819.075 / pf 0.775642 / net -632.483` (identical to the audit) |
| `node --check …/static/app.js` | **not run** | No JavaScript changed (`app.js` hash `422d9563…` unchanged) |
| Wheel build / clean install | **not run** | No packaging file, dependency or `.venv` change (`pyproject.toml` hash `8f0d6f15…` unchanged) |

---

## D. Project integrity

**Backup (new, external, verified).**
`E:\Trading bot\_backups\Trading-Bot-V2-Phase2-PrePhase2.1-20261202-134736`
— full copy of the project including `.venv`, datasets, state, historical run
artifacts and packaging metadata: **3 517 files, 1.1 GB**.
`inventory-bk-sha256.txt` holds 3 517 SHA-256 entries; `sha256sum -c` verified
**3 517 / 3 517 OK (exit 0)**. The earlier audit backup
(`…-Pre-Remediation-20261201-224836`) was not touched.

**Pre-change inventory.** 304 files outside `.venv` (SHA-256 each) + 3 213
`.venv` files (path + size): 3 517 total.

**Post-change inventory.** 306 files outside `.venv` (including this report); `.venv` file listing
**byte-for-byte identical** to the pre-change listing (3 213 entries, same paths
and sizes).

| Measure | Count |
|---|---|
| added | **2** |
| modified | **7** |
| removed | **0** |
| unexpected files | **0** |

**Added**

| File | Note |
|---|---|
| `tests/test_phase2_1_remediation.py` | new focused regression module (22 cases) |
| `reports/PHASE2_1_AUDIT_FINDINGS_REMEDIATION_REPORT.md` | this report (the only file allowed to be newly created outside the test module) |

**Modified** (all inside the approved scope)

| File | SHA-256 (post-change) | Purpose |
|---|---|---|
| `src/xauusd_bot/webui/runner.py` | `3272dd8e292882f74fcdf0d12a36279aa2a8e2b7e758b58a397f7cfbf07d1c33` | D-1 |
| `src/xauusd_bot/systems/advanced_analysis.py` | `6b84e2e6ba3dd852f7f990b12a9b26b566c6692883d3a4cd8afca79bbf04fb47` | D-4, D-6 |
| `docs/ADVANCED_TRADE_ANALYSIS_PHASE2.md` | `bd10d7098625e8abe665791d302e3511ab5905c218e644884c746b77ed4ed705` | D-3, D-5, D-6, D-7 |
| `docs/PIPELINE_ARCHITECTURE_V2_IMPLEMENTED.md` | `50e76ed710d26975817b5ff88054247686f6da8c228c539524d6f698e9fc0194` | D-2 |
| `docs/WEB_UI.md` | `b239e28327818051f883ca921504123e37e35c41fe8214319982ae63ef6ad4db` | D-1 wording |
| `tests/test_webui_runner.py` | `58eee44ab40e7839e37df2609b3c17d5010ca9b6f9257bd11966e8fa18c147a3` | D-1 expectations |
| `tests/test_webui_api.py` | `9fd0a6546533c2eff2d42d83cb3ac10a4b34aede50d5593dfa4d7c8a187d6346` | D-1 expectation |

**Removed:** none.

**Protected-file comparison (against the verified backup hashes): 174 pre-existing
protected files checked, 0 mismatched, 0 missing** (175 counting this new report,
which by definition has no backup entry and appears only in the *added* list).
The set covers `config/`, `data/`, `state/`,
`web_runs/`, `reports/`, `diagnostics/`, `scripts/`, `.rollback/`, `pyproject.toml`,
`app.js`, `server.py`, `store.py`, `broker_profile.py`, `event_ledger.py`,
`analysis_cli.py`, `audit.py`, `metrics.py`, `reporting.py`, `backtest.py`,
`config.py`, and every named trading module (`strategy.py`, `confluence.py`,
`eligibility.py`, `orders.py`, `broker.py`, `state.py`, `levels.py`, `risk.py`,
`session_calendar.py`, `streaming.py`).

Spot-checked unchanged values:

| File | SHA-256 |
|---|---|
| `config/default.yaml` | `4e2ef201dab26b3d5008f7b581931c2c82db5f5380fe560fe4b7998a82736611` |
| `data/XAUUSD_15m.csv` | `746e5cf2a649a5c4acd11928dc5a65cf715d04510d2f7f2fe35f16469730e649` |
| `state/oos_exposure.jsonl` | `7da44dd7ae95b6fbf3bb1df0f7746d433114e6e57cf64af4f104a3f0e8314b5d` |
| `src/xauusd_bot/systems/analysis_cli.py` | `05deb731248c30aea454ddc2ccab6b71b905031703e922132823256f23531bfd` |
| `src/xauusd_bot/webui/static/app.js` | `422d95636ef84c020dab936e7a0fc286ce249d369617005730675f7c05003a8d` |
| `pyproject.toml` | `8f0d6f154bc01e8a2a610b778dc2a9088318f8ef9861ca611e6762d94ce7b3c3` |

**Historical run artifacts.** Both stored analysis artifacts
(`web_runs/20261201T185244Z-3dd83917/trade_analysis.json` and the root-level
`20261201T185244Z-3dd83917-trade_analysis.json`) are `IDENTICAL` to the backup.
All `web_runs/**` files, `state/`, `data/` and `config/` are unchanged.

**`__pycache__` note (reported, not concealed).** An early inspection command that
imported the changed modules without `PYTHONDONTWRITEBYTECODE` regenerated
`src/xauusd_bot/systems/__pycache__/advanced_analysis.cpython-314.pyc` and
`src/xauusd_bot/webui/__pycache__/runner.cpython-314.pyc`. Both were restored
byte-for-byte from the verified backup
(`dc6ac82c…`, `1b4eea79…`) and re-hashed after the final test run; they are
derivable caches and will be regenerated normally when a process next imports the
modules. Those restored caches were already stale before this milestone (the
`advanced_analysis` one still contains the pre-remediation identifier
`blocker_candidate_counts`), which confirms they are build artefacts rather than
authoritative content; their bytes are nevertheless preserved exactly. No other bytecode, `.pytest_cache` or temporary file was created inside
the project (test `--basetemp` was external throughout).

---

## E. Compatibility

| Aspect | State |
|---|---|
| Current analysis schema version | `schema_version = 1` (`ANALYSIS_SCHEMA_VERSION`), emitted by `analyze()` and therefore by every new artifact (Web UI run and CLI). |
| `analysis_version` | Unchanged: `advanced_trade_analysis_v1`. |
| Historical artifacts | Readable and untouched; missing `schema_version` is not required by any code path (asserted by test). No regeneration, no overwrite, no field rewritten. |
| CLI exit codes | Unchanged `0/2/3/4/5`, precedence `3 > 4 > 5`, `O_EXCL` output creation intact. |
| CLI stdout/stderr | Unchanged; the new run-id message only replaces wording of an existing `CORRUPTED` error string. |
| Web UI status model | `COMPLETED` / `DEGRADED` / `INVALID` / `UNAVAILABLE` / `FAILED` unchanged as a vocabulary; only the classification of `NOT_AVAILABLE`/`NOT_REQUESTED` (now `DEGRADED`) and the warning wording changed. `app.js` needs no change and was not modified. |
| `report.json` contract | `advanced_trade_analysis` block keys unchanged (`status`, `filename`, `analysis_version`, `strategy_feedback_enabled`, `partial_run`, `ledger_integrity_status`, `ledger_valid`, `warnings`, `error`). |
| Strategy/execution | No change; `strategy_feedback_enabled` remains permanently `false`, and the analysis subsystem still has no write path into trading. |
| Dependencies / `.venv` | Unchanged (`.venv` listing identical; no install, upgrade or removal). |

---

## F. Remaining limitations

1. **The live Web UI on `127.0.0.1:8765` was not restarted or disturbed**, so the
   running process still executes the backend it imported at start-up. Nothing in
   this milestone confirms that the live server serves the new classification.
   A restart is required (section G).
2. **No browser/DOM verification of the analysis badge** was performed (no
   harness was used and none was requested). The badge logic reads the same
   status values; that rendering path is unverified here, as in the audit.
3. **Spacing-unverified excursion statuses still classify as `COMPLETED`.**
   `_verification_outcome` returns `VERIFIED` when only the dataset hash matched,
   even if `_calculate_excursions` fell back to
   `UNVERIFIED_M15_BAR_SPACING` / `INSUFFICIENT_BARS_TO_VERIFY_SPACING` and nulled
   every measurement. This is the same *class* of defect as D-1 but was **not**
   in the D-1 scope, and changing it would alter verdicts beyond the specified
   `NOT_AVAILABLE`/`NOT_REQUESTED` cases, so it was left untouched and reported
   instead. Recommended for the next milestone (with an explicit decision on
   whether an unverifiable cadence is `DEGRADED` or a distinct outcome).
4. **D-7 was resolved by documentation only** — exit `4` and `DEGRADED` remain two
   independent vocabularies by design.
5. **Historical artifacts keep their old semantics** (D-5). They are not
   comparable with current `gross_profit`; producing a current-schema artifact
   requires an explicit CLI run with a new output path.
6. `node --check`, wheel build and a clean-install smoke test were **not run**
   because no JavaScript or packaging file changed; stating that rather than
   implying they passed.

---

## G. Restart instructions (manual, after approval)

The running server was deliberately left alone. To load the remediated backend:

1. Find and stop **only** the existing Web UI process listening on
   `127.0.0.1:8765` (e.g. `netstat -ano | findstr :8765`, then stop that PID from
   its own console with `Ctrl+C`, or `Stop-Process -Id <PID>` after confirming the
   PID is the `xauusd_bot.webui` process — do not use a name-pattern kill).
2. Confirm the port is free: `netstat -ano | findstr :8765` returns nothing.
3. Start it again from the project root:

   ```powershell
   cd "E:\Trading bot\Trading-Bot-V2-Phase2-Advanced-Trade-Analysis"
   .\.venv\Scripts\python.exe -m xauusd_bot.webui
   ```

4. Open `http://127.0.0.1:8765/`, load the existing run
   `20261201T185244Z-3dd83917` and confirm the badge still reads
   **Advanced Trade Analysis** without a "degraded" suffix (that run is
   `VERIFIED`, so it must stay `COMPLETED`).
5. Optional acceptance check: run one new backtest and confirm the
   `advanced_trade_analysis.warnings` list states
   `MAE/MFE not measured (NOT_REQUESTED: SOURCE_HASH_NOT_IN_PROVENANCE)` only if
   the run genuinely recorded no execution-dataset hash — such a run is now
   honestly `DEGRADED` instead of `COMPLETED`.

No restart, cache clear, re-run or data migration is required for the code
changes themselves.

---

## Change audit summary

Modified (7): `src/xauusd_bot/webui/runner.py`,
`src/xauusd_bot/systems/advanced_analysis.py`,
`docs/ADVANCED_TRADE_ANALYSIS_PHASE2.md`,
`docs/PIPELINE_ARCHITECTURE_V2_IMPLEMENTED.md`, `docs/WEB_UI.md`,
`tests/test_webui_runner.py`, `tests/test_webui_api.py`.
Added (2): `tests/test_phase2_1_remediation.py`,
`reports/PHASE2_1_AUDIT_FINDINGS_REMEDIATION_REPORT.md`.
Removed (0). Unexpected (0). Protected/trading/config/data/state/historical files:
unchanged (174/174 pre-existing verified against the backup).
