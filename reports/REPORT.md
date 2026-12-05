# XAUUSD V1 — Strategy Completion and Historical Backtest Report

Generated: 2026-11-21. Engine: `xauusd-bot` in `E:\AI Work\Trading Bot V1`.
Data: `data/xauusd_m5.csv`. MT5 was not contacted, installed or configured.

> **Headline answer.** With realistic bid/ask execution and a 0.30 spread, the
> strategy is **not** profitable and **not** robust. All 27 development
> parameter combinations lose money, all 5 validation candidates lose money, and
> the single out-of-sample result (+0.21 % over six years) is statistically
> indistinguishable from zero and inconsistent with the other two periods.
> Gross edge is ~0. The project therefore does **not** justify an MT5 phase on
> performance grounds.

---

## 1. What was delivered

| Deliverable | Location |
| --- | --- |
| Completed strategy specification | `docs/STRATEGY_SPEC.md` |
| Unresolved decisions | §2 below, `docs/STRATEGY_SPEC.md` §9 |
| Data quality report | `reports/data_quality.json`, §3 below |
| Backtest engine | `src/xauusd_bot/{backtest,broker,metrics,data_quality,experiments}.py` |
| Trade logs (CSV) | `reports/scenario_{development,validation,oos}_trades.csv` |
| Performance summaries | `reports/scenario_*.json` + `.txt` |
| Equity + drawdown curves | `reports/scenario_*_equity.csv` (data) and `reports/scenario_*_equity.svg` (rendered) |
| Parameter sensitivity | `reports/experiments.json`, §6 below |
| Out-of-sample result | §7 below |
| Assumptions / unmodelled costs | §8 below |
| Known limitations | §9 below |
| Blocked official result | `reports/official_blocked.json` |

Test suite: **120 passed** (`./.venv/Scripts/python.exe -m pytest`).

## 2. Strategy decisions still requiring approval

| # | Decision | Options | Status |
| --- | --- | --- | --- |
| 1 | `confluence_tolerance_pips` | 20 / 25 / 30 pips (notes only) | **UNAPPROVED** |
| 2 | `confluence_entry_reference` | `monthly` / `weekly` / `midpoint` | **UNAPPROVED** |
| 3 | `line_credit_ownership` | `monthly` / `weekly` / `both` | **UNAPPROVED** |

Resolved during this phase (previously open): order direction now follows the
confirmed market rule (above → SELL, below → BUY), so `order_sides` is only an
optional restriction; the refresh policy is `close_all` only, and `keep_open` is
rejected by validation.

Because decisions 1–3 are unapproved, `reports/official_blocked.json` runs the
**default** configuration over the full history: 1 238 cycles, 0 candidates,
0 orders, 0 trades, `performance_valid: false`. That is the only honest
"official" figure today — there is no approved strategy to measure.

## 3. Historical data quality

| Property | Value |
| --- | --- |
| Source | `data/xauusd_m5.csv` (copied from the sibling historical folder; original untouched) |
| Instrument | XAUUSD |
| Timeframe | M5 (inferred: 300 s nominal step) |
| First / last | 2004-06-11 07:15 → 2026-01-30 23:55 |
| Candles | 1 443 451 |
| Duplicate timestamps | 0 |
| Invalid OHLC | 0 |
| Zero-range candles | 34 194 (2.37 %) |
| Weekend candles | 0 |
| Gaps / missing bars | 27 563 gaps, ≈ 832 814 bars missing |
| Coverage (24×5 assumption) | 87.32 % |
| Price range | 381.10 → 5 597.60 |
| Price series | one series only; treated as **bid** |
| Spread history | not available |

Two multi-week holes matter for the out-of-sample period:

* 2025-09-12 23:45 → 2025-10-15 07:55 (776 h, ≈ 9 313 bars)
* 2026-01-13 14:15 → 2026-01-22 18:50 (220 h, ≈ 2 646 bars)

Those weeks are absent, not flat. Timestamps are naive; the originating broker
offset is unknown and the engine treats them as UTC.

Resolution verdict: M5 is the minimum preferred execution timeframe, so a
bar-level simulation is defensible — but it is **not** tick-accurate, and every
figure below is bar-level.

## 4. Engine correctness

* One chronological pass; levels come only from periods closed at or before the
  bar open (no lookahead, asserted by tests).
* Identical `Strategy`/`eligibility`/`orders` code paths for replay and paper.
* Bid/ask reconstruction, gap fills, stop-first same-bar resolution with a
  published ambiguity count, adverse slippage on market exits only.
* Cost bridge `net = gross − spread − commission − slippage − swap`, asserted on
  every run; a broken trade log raises instead of reporting.
* Deterministic: repeated runs produce byte-identical JSON.

Ambiguous same-bar executions: 6 (dev), 1 (validation), 16 (OOS) — i.e. ≤ 3 % of
trades, always resolved as the stop.

## 5. Performance — exploratory scenario

Scenario `tol=30, ref=weekly, own=weekly` — the combination that survived the
development→validation protocol. **Exploratory, not approved.**

| Metric | Development 2005-2014 | Validation 2015-2019 | Out-of-sample 2020-2026 |
| --- | --- | --- | --- |
| Base candles | 644 313 | 349 370 | 421 365 |
| Cycles | 590 | 295 | 353 |
| Trades | 718 | 324 | 498 |
| Win rate | 47.5 % | 46.3 % | 50.6 % |
| Gross P/L | +50.11 | −54.82 | +170.69 |
| Costs (spread only) | 215.40 | 97.20 | 149.40 |
| **Net P/L** | **−165.29** | **−152.02** | **+21.29** |
| Return | −1.65 % | −1.52 % | +0.21 % |
| Profit factor | 0.92 | 0.85 | 1.01 |
| Max balance DD | 224.80 (2.25 %) | 188.52 (1.88 %) | 163.98 (1.64 %) |
| Max equity DD | 229.21 (2.29 %) | 193.54 (1.93 %) | 166.71 (1.67 %) |
| Avg win / avg loss | 5.85 / −5.73 | 5.82 / −5.89 | 5.92 / −5.97 |
| Max consecutive losses | 11 | 8 | 8 |
| Long net / short net | −17.56 / −147.73 | −1.83 / −150.19 | +46.37 / −25.08 |
| Ambiguous executions | 6 | 1 | 16 |

Activity (development): 8 062 candidates, 4 421 accepted (3 471 standalone
Monthly, 1 139 confluence), 700 ambiguous confluences blocked, 2 752 standalone
Weekly rejected; 1 591 orders placed, 718 filled, 871 cancelled at refresh;
exits 345 stop / 321 target / 52 refresh.

Reconciliation passed on all three periods (trades = wins + losses + breakeven;
final balance = initial + Σnet; Σnet = Σgross − Σcosts).

## 6. Parameter sensitivity (development, 27 combinations)

Every combination is net-negative. Full table in `reports/experiments.json`.

| Range across the grid | Net P/L |
| --- | --- |
| Best | −165.29 (tol 30 / weekly / weekly) |
| Median | ≈ −250 |
| Worst | −377.87 (tol 30 / midpoint / both) |
| Gross P/L best | +50.11 (same combination) |

Patterns, stated cautiously because none of these is significant:

* `midpoint` is consistently the worst entry reference; `weekly` is the least bad.
* `tol=30` trades less (632–718) than `tol=20` (695–794) because more line pairs
  become confluences instead of standalone Monthly candidates.
* `ownership=weekly` produces more trades (712–794) because Weekly credits do not
  block repeat Monthly use within a cycle.

Cost sensitivity for the selected combination (development):

| Spread (price) | pips | Trades | Win rate | Gross | Net | PF |
| --- | --- | --- | --- | --- | --- | --- |
| 0.00 | 0 | 721 | 50.0 % | +86.40 | **+86.40** | 1.04 |
| 0.20 | 2 | 719 | 48.1 % | +21.35 | −122.45 | 0.94 |
| 0.30 | 3 | 718 | 47.5 % | +50.11 | −165.29 | 0.92 |
| 0.50 | 5 | 716 | 45.3 % | −29.52 | −387.52 | 0.83 |
| 0.80 | 8 | 709 | 41.3 % | −112.02 | −679.22 | 0.72 |

At a hypothetical zero spread the best combination earns +86 over ten years on a
10 000 account — 0.86 % total, about 0.12 per trade, i.e. noise. A 2-pip spread
erases it. **The strategy has no cost-surviving edge.**

Note that gross P/L is not monotonic in spread because the spread also changes
which limits are touched.

## 7. Out-of-sample verdict

The protocol is honest: rank 27 combinations on development, take the top 5,
evaluate on validation, and report the validation winner once on 2020–2026.

* 0 of 5 shortlisted combinations were net-positive in validation.
* The validation winner (tol 30 / weekly / weekly) was **negative in both**
  development (−165) and validation (−152).
* Its out-of-sample result, +21.29 over 6.08 years (498 trades, PF 1.01), is
  0.21 % of the initial balance — roughly 3.5 per year. That is within noise,
  and it does not rehabilitate a strategy that lost in the two earlier periods.

Choosing the combination that happened to be least-bad on validation and then
reporting its out-of-sample number would be exactly the in-sample optimisation
this exercise was meant to avoid. It is reported above for completeness, and it
is **not** evidence that the strategy works.

## 8. Assumptions and unmodelled costs

Assumptions: bid input series; 100 oz per lot; fixed 0.30 spread (scenario, not
broker-verified); timestamps treated as UTC; no margin/leverage model; fills at
the limit price except gap fills at the open.

Not modelled: **swap**, historical variable spread, **commission** (no broker
schedule), **slippage** (assumed zero on market exits), latency, requotes,
partial fills, order rejection, and the **overnight-flat rule** (broker server
timezone and session close are not established). No result here is compliant
with the overnight rule.

Every run labels this: "Cost model incomplete: results are cost-assumption-based,
not a broker-verified net result."

## 9. Known limitations

1. M5 is the finest data available: intrabar sequencing is unknown, so only
   stop-first conservatism and an ambiguity count stand in for tick data.
2. Two multi-week data holes fall inside the out-of-sample period.
3. One fixed spread covers 22 years in which gold moved from 380 to 5 597.
4. The weekly refresh forces exit; 52/12/9 positions were closed by refresh, so
   the strategy never holds longer than a cycle.
5. Small absolute P/L per trade (≈ ±6) against a 10 000 balance means results are
   sensitive to costs and to fill assumptions, and are not scalable without
   re-testing at other sizes.

## 10. Reproducing these numbers

```bash
cd "E:/AI Work/Trading Bot V1"
./.venv/Scripts/python.exe -m pytest                       # 120 tests

# Rendering the curves (standard library only, no plotting dependency)
./.venv/Scripts/python.exe scripts/plot_curves.py \
  reports/scenario_oos_equity.csv reports/scenario_oos_equity.svg "Out-of-sample"

./.venv/Scripts/xauusd-bot.exe data-report --json reports/data_quality.json

./.venv/Scripts/xauusd-bot.exe experiments --report reports/experiments.json

./.venv/Scripts/xauusd-bot.exe backtest --period development \
  --tolerance 30 --reference weekly --ownership weekly \
  --report reports/scenario_development.json \
  --trades-csv reports/scenario_development_trades.csv \
  --equity-csv reports/scenario_development_equity.csv --summary-only

./.venv/Scripts/xauusd-bot.exe backtest --start 2005-01-01 --end 2026-01-30 \
  --report reports/official_blocked.json --summary-only
```

## 11. What would change the conclusion

* Approved values for the three decisions, so a non-blocked official run exists.
* Tick or M1 data to replace the stop-first assumption (expect it to make results
  slightly worse, not better: stop-first is already conservative on shorts and
  generous on nothing).
* A real spread series and a broker fee schedule.
* A session calendar, so the overnight rule can be simulated — it can only
  remove trades, never add them.

None of these is likely to turn a ~0 gross edge into a robust one. The honest
recommendation is to treat V1 as a correctly-specified, correctly-simulated
strategy that does **not** demonstrate an edge, and not to proceed to MT5
integration on this evidence.
