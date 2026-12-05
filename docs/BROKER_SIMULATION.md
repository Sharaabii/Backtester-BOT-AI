# Hypothetical Broker Simulation Profile

## Purpose and safety

This profile lets Trading Bot V1 simulate broker/account assumptions while the
actual broker and demo-account specifications are not yet available. It is a
scenario configuration, **not broker-retrieved information**.

The profile is stored separately at:

`state/broker_simulation_profile.json`

It is applied to a fresh per-run Settings object by CLI Backtest, CLI Paper,
CLI Experiments and the Web UI. It never edits `config/default.yaml`, changes
the original Pine Script, enables MT5, or activates Live execution.

All defaults carry the status:

`HYPOTHETICAL_NOT_BROKER_VERIFIED`

The default profile is used in memory if no saved profile exists. Loading that
default does not automatically persist it; the user saves it from the Broker
Simulation panel.

## Profile fields

### Account

| Field | Meaning | Current support |
|---|---|---|
| Currency | Account reporting currency | USD only |
| Initial balance | Starting accounting balance | Applied per run |
| Contract size (oz/lot) | Ounces per 1.00 XAUUSD lot | Applied to P/L; default 100 oz is unverified |
| Leverage | Nominal leverage ratio | Stored/displayed only; no margin/stop-out simulation |
| Account type | Standard / Raw / Custom | Informational label only |
| Min lot / lot step / max lot | Volume constraints | Validated and displayed; the run lot size still comes from the configuration |

### Instrument

| Field | Meaning | Current support |
|---|---|---|
| Symbol | Instrument identifier | `XAUUSD` only |
| Pip size | Price units per pip | Fixed at `0.10`; any other value is rejected because it would misprice every stop and target |
| Tick size / minimum price increment | Smallest price step | Validated and displayed; execution still uses the configured `price_decimals` |

The current P/L engine is USD-denominated. Non-USD accounts are rejected rather
than silently converted with an invented FX rate.

### Trading session / overnight flat

| Field | Meaning |
|---|---|
| Timezone | IANA timezone, such as `America/New_York` |
| Session close | Local `HH:MM` session close |
| Close days | Fixed Monday-Friday flat events for V1; a weekday cannot be omitted |
| Flat buffer | M15-aligned minutes before close |
| Cancel pending | Mandatory; cannot be disabled |

The confirmed V1 rule requires no position to remain open overnight. The panel
therefore allows the schedule to be edited but does not allow the daily-flat
rule to be turned off. The default 17:00 `America/New_York` close is a synthetic
assumption inferred from historical market-session gaps. It is not a verified
broker specification.

The engine closes positions using the available bar-open quote inside the
pre-close window and cancels pending orders first. If a data gap skips the
required window while exposure remains, replay aborts as `SessionCloseMissed`;
it does not invent a price or silently keep exposure open.

### Costs and rollover

| Field | Meaning | Applied behavior |
|---|---|---|
| Fallback spread | Price units | Single-price data only; not added to Bid/Ask OHLC |
| Commission basis | `per_lot_round_turn`, `per_lot_per_side`, `not_modelled` | Exactly one basis is charged; per-side values are doubled into the engine's round-turn number |
| Commission value | USD in the selected basis | Charged once on close per closed trade |
| Commission minimum per order | Optional USD floor | Applied as `max(round_turn, minimum)` on one closed trade (one order round trip) |
| Slippage per market/stop exit | Adverse price units | Applied to configured market/stop exit reasons |
| Swap BUY / SELL per lot/night | Signed USD per 1.00 lot | Accrued when the corresponding rollover is crossed |
| Rollover time/timezone | Local rollover instant | DST-aware via IANA timezone |
| Rollover days | 0=Mon through 6=Sun | Configurable chargeable weekdays |
| Triple-swap weekday/multiplier | Extra rollover multiplier | Applied on the selected weekday |

Positive swap is charged as a cost; negative swap is a credit. Blank commission,
slippage or swap values remain explicitly **NOT MODELLED** and are never read as
"the broker charges zero".

Commission requires an explicit basis so two bases cannot both be charged. The
engine stores a single closing charge, so a per-side tariff must be entered as
per-side (it is doubled once, in validation) rather than pre-doubled by hand.
Tiered and percentage commission are refused, not guessed.

### Bid/Ask and spread accounting

The primary M15 dataset contains separate Bid and Ask OHLC. The broker uses the
correct quote side for entries and exits. This spread is already represented
in the quotes, so `spread_cost` is not deducted again. The profile's fallback
spread is only used when a single-price dataset requires reconstruction.

### Margin limitations

Leverage is currently informational only. `margin.mode` accepts only
`not_modelled`: the engine does not calculate used margin, free margin, margin
level, stop-out, margin calls, or broker-specific tiered margin. Optional
`margin_call_percent` / `stop_out_percent` values are stored as reference
thresholds and are **never enforced**; the profile records
`"enforcement": "NOT_MODELLED_REPORT_ONLY_VALUES_IF_PRESENT"`. Do not interpret
this profile as a complete margin/risk engine.

### Session calendar provenance

Holiday and early-close entries are simulation assumptions. The profile records
their `source` and `confirmed` flag, and every entry created in the UI or from a
CSV import stays at `confirmed=false` until the user replaces it with verified
broker data. The calendar fingerprint recorded with each run covers the
schedule, holidays, early closes, quote-age policy and stale-quote policy.

## Required broker details before demo

Before using this as a broker-specific profile, verify from the actual account
and symbol specification:

- account currency and account type;
- XAUUSD contract size per lot;
- lot minimum, lot step and volume maximum;
- leverage and any instrument-specific margin tiers;
- stop-out and margin-call percentages;
- commission per side/round-turn and minimum charges;
- average/variable spread by session;
- slippage/market-execution assumptions;
- BUY and SELL swap rates, units and sign convention;
- triple-swap day and multiplier;
- rollover time and timezone;
- trading days, session close and holiday schedule;
- broker server timezone/DST policy.

No field should be described as broker verified until it has been checked
against the account's official contract/specification or a demo terminal.
