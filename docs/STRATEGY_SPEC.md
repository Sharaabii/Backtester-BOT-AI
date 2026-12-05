# XAUUSD Trading Bot V1 — Strategy and Execution Specification

Status: **V1 rules are implemented for historical simulation. The confluence
 tolerance remains unapproved; broker-specific operating terms remain
 hypothetical until verified against a demo account.**

This document describes the current code path. It distinguishes confirmed
strategy rules from simulation assumptions and unresolved external inputs.

## 1. Scope

The strategy uses exactly two higher-timeframe references:

- the last **completed Monthly** candle;
- the last **completed Weekly** candle.

The strategy excludes static levels, Daily levels, pivots, trend analysis, swing
high/low detection, candlestick patterns, breakout/pullback/leg detection, news
or war filters, sentiment, AI, and ML.

The current implementation is XAUUSD-only. It is a historical simulation
system; MT5 Demo and Live deployment are future stages and live execution is
not enabled.

## 2. Dynamic Line construction

For each completed Monthly or Weekly candle:

```text
Step      = (High - Low) / 8
Level[i]  = Low + i * Step, i = 0..8
```

There are nine lines: Level 0 is Low, Level 4 is the exact midpoint, and Level 8
is High. Stable identifiers identify the instrument, timeframe, period and
level index.

Only completed higher-timeframe candles are eligible. A forming Monthly or
Weekly High/Low never becomes a strategy reference.

The production engine does **not** aggregate M15 or H4 data to construct
higher-timeframe levels. It reads native Bid/Ask candles directly from
`data/XAUUSD_1M.csv` for Monthly lines and `data/XAUUSD_1W.csv` for Weekly
lines. The formula above is applied to the Bid High and Bid Low of each native
completed candle. `data/XAUUSD_15m.csv` is an execution-only feed for simulated
intraday fills and exits; `data/XAUUSD_4h.csv` is retained but inactive.

The native files carry UTC period-open timestamps. Weekly candles in the
provided source open Monday 00:00 UTC; Monthly candles open at the first day of
the month 00:00 UTC. The production feed only releases a LevelSet when the
source candle's exclusive period end is less than or equal to the replay clock,
so forming periods are never visible. The exact Weekly boundary still needs
verification against the original TradingView symbol/session. The Pine source
uses `request.security(..., "W", high[1])` without an explicit session, so do
not silently reinterpret the native source boundary until the chart symbol
and an observed weekly candle open are confirmed.

## 3. Confluence and candidate eligibility

`confluence_tolerance_pips` is the maximum distance between a Monthly line and
a Weekly line. It is **not** total zone width. The project convention is
1 XAUUSD pip = 0.10 price units.

| Rule | Condition | Outcome |
|---|---|---|
| A | Monthly line and Weekly line are within tolerance | Eligible CONFLUENCE candidate |
| B | Monthly line has no Weekly line within tolerance and is unused | Eligible STANDALONE_MONTHLY candidate |
| C | Weekly line has no Monthly match | Never tradable as standalone Weekly |

If one Monthly line is within tolerance of two or more Weekly lines, that
candidate is ambiguous and blocked. No pairing is guessed, and the Monthly line
is not re-offered as standalone. Weekly lines matched by a Monthly line are not
standalone candidates.

Only `strategy.confluence_tolerance_pips` remains a manual/unresolved strategy
parameter. It is intentionally null in `config/default.yaml`. The exploratory
Experiments grid uses 20, 25 and 30 pips unless overridden; these are research
scenarios, not approved official values.

## 4. Direction, First-Touch and order placement

Direction is relative to the current market price available at the simulated
bar open:

- eligible levels above the market produce SELL Limit opportunities;
- eligible levels below the market produce BUY Limit opportunities;
- an exactly-at-market reference is not traded.

For a two-line Monthly + Weekly confluence zone, Entry Reference is automatic:

- **BUY:** select the highest-priced eligible member line, because it is first
  reached as price approaches the zone from above.
- **SELL:** select the lowest-priced eligible member line, because it is first
  reached as price approaches the zone from below.

The existing pending-order offsets remain:

```text
BUY Limit  = selected line + 0.50
SELL Limit = selected line - 0.50
```

The current cycle selects up to the nearest two eligible candidates above and
the nearest two below the market, subject to the combined cap of four pending
orders and the maximum of two open positions. Ties are deterministic. A limit
that would land on the wrong side of the current market is rejected.

`confluence_entry_reference` is retained only for legacy configuration
compatibility; it is not an execution choice and is not an Experiments axis.

## 5. Directional credit ownership and order lifecycle

Pending creation, submission, rejection and cancellation do not consume credits.
A credit is consumed only after the broker confirms that an order filled and a
position opened.

For a two-line confluence:

| Confirmed fill | Monthly credit | Weekly credit | Opposite direction |
|---|---|---|---|
| BUY | BUY consumed | BUY consumed | Both SELL credits remain |
| SELL | SELL consumed | SELL consumed | Both BUY credits remain |

A standalone Monthly fill consumes only its own Monthly credit in the filled
direction. Weekly-alone trading remains prohibited.

`line_credit_ownership` remains only as a legacy compatibility key; it is
ignored by the active execution path. Zone-wide consumption is automatic.

### Pending sibling protection

After a confluence fill, every other pending order in the same cycle, for the
same Monthly + Weekly member pair and direction, is invalidated. Opposite-side
orders, unrelated zones, standalone Monthly orders, and orders from another
cycle are not affected. Cancellation must be confirmed. An uncertain or failed
invalidation aborts the replay and preserves the confirmed fill/credit state.

### Refresh

A newly completed Monthly/Weekly period pair creates a new cycle. Refresh:

1. cancels old pending orders and confirms they are gone;
2. closes all old open positions;
3. resets operational credits only after required operations succeed;
4. creates fresh order identities for the new cycle, even if prices are
   numerically unchanged.

A failed cancel/close prevents the new cycle from proceeding. No overnight
position is intended to remain open under the confirmed V1 strategy.

## 6. Position sizing and risk assumptions

| Item | Current setting |
|---|---:|
| Instrument | XAUUSD |
| Base lot size | 0.01 |
| Contract size | 100 oz per 1.00 lot — **unverified simulation assumption** |
| Initial balance | USD 10,000 in the default hypothetical profile |
| Stop Loss | 60 pips = $6.00 from actual entry |
| Take Profit | 60 pips = $6.00 from actual entry |
| Max pending orders | 4 combined |
| Max open positions | 2 |

Under the current 100 oz/lot assumption, 0.01 lot represents 1 oz and a $1.00
price move represents approximately $1.00 P/L before costs. This conversion is
used by the P/L engine but must be verified against the eventual broker's
XAUUSD contract specification.

## 7. Streaming historical replay and information availability

All production historical replay routes (CLI backtest, CLI paper, CLI
Experiments and Web UI) use `CsvReplayFeed` and `run_replay`. Experiments create
a fresh feed and fresh strategy/broker/state/aggregator for each evaluation.
`MemoryReplayFeed` is retained only for explicit in-memory tests and library
calls. Inspection commands (`levels`, `candidates`, `data-report`) may load data
eagerly because they do not perform a trading replay.

The primary CSV timestamps represent M15 **bar open** in UTC. Each bar covers
`[T, T+15 minutes)`.

At `T`, Strategy can access only:
- current Bid/Ask Open;
- current simulated timestamp;
- completed Monthly and Weekly LevelSets;
- strategy/broker state.

Only after the open-phase decision is complete does the feed parse/construct
the current candle's full Bid/Ask OHLC and publish `CompletedCandleEvent`.
The broker may then evaluate the completed price range for that interval. The
next CSV row is not read until the current bar's close processing finishes.

Orders placed at bar open may fill later in that same M15 candle if price crosses
the limit after the open. This is causally valid and is not a retroactive fill.
Strategy never receives the current candle's High/Low/Close when making the
open-time decision.

`IncrementalPeriodAggregator` retains only forming Monthly/Weekly buckets and
the latest published completed LevelSet for each. A period becomes available
when its period-end timestamp is at or before the simulated time. There is no
full-history LevelSet table exposed to Strategy.

### Warm-up and leading partial periods

Bars before a requested trade start are consumed for valid Monthly/Weekly
warm-up but cannot create candidates or orders. If insufficient completed
period data exists, levels are not fabricated.

The first Weekly bucket (2004-W53) is genuinely partial in the current dataset
and is excluded. The January 2005 leading Monthly bucket is also currently
excluded by the conservative calendar-start rule. Dataset inspection suggests
all January weekdays are present and the only leading absence is the weekend,
but official session-calendar proof has not been adopted into the engine. Do
not promote January 2005 without a verified session/calendar rule.

## 8. Historical quote and execution model

The configured primary dataset contains separate Bid and Ask OHLC. The broker
uses the appropriate side directly:

- BUY Limit fills against Ask;
- SELL Limit fills against Bid;
- long exits use Bid;
- short exits use Ask.

The quote sides already contain the spread. The configured fixed spread is a
fallback for legacy single-price data only and is **never added again** to
Bid/Ask candles.

A strict gap-through rule determines whether a pending limit fills at the
limit or the bar's opening quote. Existing Broker rules are retained.

### Conservative entry-candle exit policy

M15 OHLC does not establish the actual sequence of intrabar ticks. For a
position opened in the current candle:

- a TP touch is never credited in the entry candle;
- if the adverse SL quote is touched, the simulator assumes the stop occurred
  after entry and closes conservatively at the stop execution price;
- if both SL and TP are touched, SL wins;
- if only TP is touched, the position remains open for a later candle.

This can conservatively record an SL even if the true intrabar stop touch came
before the pending fill. It does not reconstruct a tick path. Existing positions
opened before the current candle continue to use `stop_first` when both brackets
are touched, with ambiguity recorded.

Reports include entry-candle metrics: entries closed in the entry candle,
conservative entry-candle SL exits, TP touches not credited, positions deferred
to a later candle, and later-candle exits.

## 9. Hypothetical broker simulation profile

The local Web UI includes a **Broker Simulation** panel. Its profile is saved
separately to `state/broker_simulation_profile.json`; it does not modify
`config/default.yaml` and does not enable MT5 or Live execution. CLI backtest,
Paper and Experiments commands apply the saved profile per run, or use the
visible hypothetical default when none has been saved.

The profile supports:
- USD account balance and contract-size assumptions;
- informational leverage;
- IANA session timezone, session close time, close weekdays and a pre-close
  buffer;
- fallback spread for single-price feeds;
- round-turn commission per lot;
- adverse exit slippage;
- long/short swap per lot per rollover night;
- rollover time/timezone/days and triple-swap weekday/multiplier.

V1's overnight-flat rule is mandatory in simulation. The profile can configure
the assumed timezone, close time and buffer; the Monday-Friday flat days cannot be omitted. It cannot disable daily flat. The default 17:00
`America/New_York` schedule was inferred from dataset session gaps and is **not
verified broker hours**. If an active position or pending order crosses a
required flat deadline because the pre-close data bar is missing, replay aborts
rather than silently carrying exposure. Pending orders are cancelled with
confirmation before positions are closed.

Leverage is informational only. Margin requirements, margin call and stop-out
are not modelled. Broker-specific fields remain hypothetical until verified
against the demo account.

## 10. Cost model

- **Spread:** Bid/Ask M15 quotes are used directly; no second spread charge is
  added. The fixed profile spread is used only for single-price data.
- **Commission:** optional round-turn USD amount per 1.00 lot; applied when the
  trade closes. It remains unmodelled when blank.
- **Slippage:** optional adverse price amount applied to market/stop exits; it
  remains unmodelled when blank.
- **Swap:** optional signed BUY and SELL amount per 1.00 lot per rollover day,
  with configurable rollover weekday set, timezone and triple-swap weekday.
  It remains unmodelled when the needed rates are blank.

No zero cost should be interpreted as proof that the real broker charges no
cost. Commission basis, slippage distribution, swap rate, triple-swap day,
rollover time and contract size must be verified before net-realistic performance
claims.

## 11. End-of-day flat policy

The strategy requires every open position to be closed before the nightly
market/session close, and pending entries must be cancelled so they cannot open
new exposure into the close. The simulation profile specifies an assumed
broker/session timezone, close time, weekdays and buffer. The engine closes at
the first available M15 bar open inside the pre-close window and records a
`SESSION_FLAT` event.

If a data gap skips the required window while an open position or pending order
remains, a distinct `SessionCloseMissed` abort is raised and partial results are
persisted as ABORTED. The engine does not fabricate a price to close exposure.

The default 17:00 New York session template is an editable hypothesis, not a
verified broker schedule. This schedule must be checked against the selected
broker before Demo testing.

## 12. Research protocol and OOS governance

| Period | Configured dates |
|---|---|
| Development | 2005-01-01 to 2014-12-31 |
| Validation | 2015-01-01 to 2019-12-31 |
| OOS | 2020-01-01 to 2026-01-30 |

Experiments vary **confluence tolerance only**. Development ranks the candidates;
Validation confirms the shortlist; the selected setting is evaluated on OOS.
Entry reference and credit ownership are fixed automatic rules and must never
be treated as optimization dimensions.

An append-only OOS exposure log records the run id, period/range, data hash,
source hash, effective settings hash and prior exposure count whenever a run
uses the configured OOS interval. It is a transparency warning, not a lock.
Repeated OOS inspection or parameter changes informed by OOS outcomes can
compromise independent evidence. A manually selected full-history range is not
an independent OOS result.

## 13. Run provenance and reports

New Web UI runs record:
- SHA-256 of the selected dataset;
- SHA-256 of the engine source tree;
- SHA-256 of effective settings;
- streaming mode;
- entry-candle execution policy;
- hypothetical broker profile snapshot;
- OOS exposure information where applicable.

Historical reports created by older M5/manual-reference/manual-ownership or
pre-conservative-exit engines remain preserved as legacy artifacts. See
`reports/README.md`; they are not directly comparable with current V1 results.

## 14. Known limitations and future requirements

1. **Weekly TradingView alignment:** current ISO Monday 00:00 UTC definition is
   not confirmed against the target TradingView chart symbol/session. Obtain
   the exact chart symbol and at least one observed weekly candle-open time
   before changing it.
2. **January 2005 Monthly:** remains conservatively excluded until authoritative
   session-calendar completeness is confirmed.
3. **Intrabar order:** exact entry/SL/TP sequencing requires Tick Bid/Ask data;
   M15 OHLC cannot prove it.
4. **Broker profile:** session, contract size and leverage defaults are
   hypothetical until verified.
5. **Margin model:** margin, margin call and stop-out are not implemented.
6. **Costs:** commission, slippage and swap are not modelled until user-supplied
   broker values are entered.
7. **MT5:** the adapter is not part of the current historical-simulation
   acceptance and Live remains disabled.
