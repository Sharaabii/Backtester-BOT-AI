# Trading Bot V1 — Remediation Changelog (2026-11-24)

This changelog describes the changes made to the isolated project copy based on
`Trading-Bot-V1_2026-11-24.zip`. The uploaded original ZIP was not modified.

## 1. Broker Simulation panel and per-run profile

- Added a local Web UI **Broker Simulation** page and API for a persistent
  hypothetical broker profile stored separately at
  `state/broker_simulation_profile.json`.
- The profile covers USD account balance, XAUUSD contract-size assumption,
  informational leverage, timezone-aware session close, M15-aligned flat
  buffer, single-price fallback spread, round-turn commission, adverse exit
  slippage, long/short swap, rollover weekdays, and triple-swap assumptions.
- Profile values are applied to a fresh Settings instance per simulation run;
  `config/default.yaml` remains the official base configuration and is not
  rewritten by the panel.
- The profile is explicitly marked
  `HYPOTHETICAL_NOT_BROKER_VERIFIED`. The 100 oz/lot, 1:100 leverage and
  17:00 America/New_York session template are assumptions, not broker facts.
- Applying the profile to a live-mode or live-enabled Settings object is
  rejected. No MT5 connection or live execution is enabled.
- The account P/L engine currently supports USD only. Leverage is informational;
  used margin, free margin, margin call, margin level and stop-out are not
  simulated.

## 2. Mandatory overnight-flat simulation

- The hypothetical simulation profile applies the confirmed V1 rule: pending
  orders are cancelled and open positions closed before the configured daily
  session close.
- A close schedule must cover every weekday Monday-Friday; the profile cannot
  omit a weekday or disable daily flat.
- The close time and timezone remain editable because the current 17:00 New
  York template is not verified against the user's broker.
- If a data gap skips the required pre-close window while orders or positions
  remain, the replay aborts with `SessionCloseMissed`; it does not fabricate an
  execution quote or silently carry exposure overnight.
- Session-close event metrics distinguish per-session counts from cumulative
  totals.

## 3. Swap rollover correction

- Fixed rollover accounting so an intraday bar before the configured rollover
  no longer advances the last-processed date and skips that night's charge.
- Rollover is timezone/DST aware, supports configured chargeable weekdays and
  triple-swap weekday/multiplier, and only charges positions that existed before
  the rollover instant.
- Positive swap is treated as a cost; negative swap as a credit.

## 4. Cost and run transparency

- Backtest cost metadata now records quote mode and whether spread is already
  embedded in Bid/Ask, fallback spread, commission/slippage/swap values,
  rollover settings, session-flat settings and account assumptions.
- Broker-profile warnings are surfaced in CLI results and reports.
- OOS exposure tracking remains append-only and records dataset/source/settings
  fingerprints. It warns about repeated OOS exposure but does not lock the user
  out of OOS runs.
- CLI backtest and experiments reports include run provenance hashes.

## 5. Historical artifact protection

- Default CLI Backtest and Experiments reports use unique timestamped filenames.
- JSON reports and optional Trades/Equity CSV outputs are created exclusively;
  an existing path is never overwritten.
- The legacy reports are preserved and identified in `reports/README.md` as
  historical artifacts from older datasets/execution policies.

## 6. Packaging and documentation

- Corrected setuptools package discovery so `xauusd_bot.webui` and its static
  HTML/CSS/JavaScript assets are included in built wheels.
- Updated README, strategy specification, Web UI and Broker Simulation docs,
  configuration comments, and report archive notes to match the current V1
  implementation.
- Added `.gitignore` entries for the hypothetical broker profile, OOS log and
  lock files.

## 7. Validation

- Latest full test suite: **452 passed, 0 failed, 0 skipped**.
- `node --check` passed for `src/xauusd_bot/webui/static/app.js`.
- Built a wheel and verified it contains `xauusd_bot.webui` and all static
  assets; installed the wheel into an isolated target and verified
  `python -m xauusd_bot.webui --help`.
- Browser automation could not be run in this container because Chromium's
  navigation to loopback was blocked by the environment (`ERR_BLOCKED_BY_ADMINISTRATOR`).
  Existing Python API tests pass; browser rendering is therefore not claimed
  as newly verified for this remediation.

## 8. Remaining external inputs and limitations

- TradingView chart symbol/session is still required to reconcile exact Weekly
  period boundaries with the original Pine indicator. ISO Monday 00:00 UTC is
  retained until the chart symbol and an observed weekly candle open are
  supplied.
- January 2005 appears to contain all weekday sessions in the dataset, but an
  authoritative session/holiday calendar is still needed before treating the
  leading Monthly bucket as complete. The conservative exclusion remains.
- Actual broker terms are still needed for contract size, leverage/margin rules,
  commission minimum/basis, slippage, swap, rollover and session close.
- M15 OHLC cannot reconstruct tick order inside a bar. The conservative
  entry-candle policy remains an approximation; tick Bid/Ask data is needed for
  exact intrabar ordering.
- Commission, slippage and swap remain unmodelled until values are entered in
  the hypothetical profile. Margin call/stop-out remain unimplemented.
- `strategy.confluence_tolerance_pips` intentionally remains unset in
  `config/default.yaml`; it is the only unresolved strategy parameter. No
  profitability claim is made from the historical diagnostic runs.
- Demo and Live deployment remain out of scope and disabled.
