"""Console, JSON and CSV report formatting for replay and research outputs."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Mapping, Sequence

from .backtest import BacktestResult
from .levels import LevelSet
from .state import BotState
from .strategy import CycleResult
from .time_utils import format_user_datetime


def format_levels(level_set: LevelSet | None, title: str) -> list[str]:
    if level_set is None:
        return [f"{title}: no completed candle available"]
    candle = level_set.candle
    lines = [
        f"{title} {level_set.period}  "
        f"O {candle.open:.2f} H {candle.high:.2f} L {candle.low:.2f} "
        f"C {candle.close:.2f}  step {level_set.step:.4f}",
    ]
    for level in level_set.levels:
        lines.append(f"  L{level.index}  {level.price:12.2f}  {level.level_id}")
    return lines


def format_cycle(
    result: CycleResult,
    *,
    show_levels: bool = True,
    display_timezone: str = "Asia/Tehran",
) -> list[str]:
    lines: list[str] = []
    if show_levels:
        lines.extend(format_levels(result.monthly, "MONTHLY"))
        lines.extend(format_levels(result.weekly, "WEEKLY"))
        lines.append("")
    lines.append(
        f"As of {format_user_datetime(result.as_of, display_timezone)} "
        f"({display_timezone})  cycle {result.cycle_id}"
    )
    if result.market_price is not None:
        lines.append(f"Market reference price: {result.market_price:.2f}")
    if result.blocked_reasons:
        lines.append(
            "Cycle blockers: " + ", ".join(reason.value for reason in result.blocked_reasons)
        )
    if result.missing_settings:
        lines.append("Unresolved settings: " + ", ".join(result.missing_settings))

    accepted = result.accepted
    lines.append(f"Candidates: {len(accepted)} accepted / {len(result.rejected)} rejected")
    for evaluation in result.evaluations:
        candidate = evaluation.candidate
        prices: list[str] = []
        if candidate.monthly is not None:
            prices.append(f"M {candidate.monthly.price:.2f}")
        if candidate.weekly is not None:
            prices.append(f"W {candidate.weekly.price:.2f}")
        distance = (
            f" distance {candidate.distance_pips:.2f} pips"
            if candidate.distance_pips is not None
            else ""
        )
        detail = ", ".join(reason.value for reason in evaluation.reasons)
        reference = (
            f" ref {evaluation.reference_price:.2f}"
            if evaluation.reference_price is not None
            else " ref n/a"
        )
        lines.append(
            f"  [{'OK ' if evaluation.eligible else 'NO '}] {candidate.kind.value:<19} "
            f"{candidate.key}  {' '.join(prices)}{distance}{reference}  {detail}"
        )

    if result.order_plan is not None and result.order_plan.orders:
        lines.append("Planned orders:")
        for order in result.order_plan.orders:
            lines.append(
                f"  {order.side:<4} {order.entry_price:.2f}  SL {order.stop_loss:.2f}  "
                f"TP {order.take_profit:.2f}  {order.order_id}"
            )
    elif result.order_plan is not None:
        lines.append("Planned orders: none")
    if result.order_plan is not None and result.order_plan.skipped:
        lines.append("Skipped candidates:")
        for key, reason in result.order_plan.skipped:
            lines.append(f"  {key}  {reason.value}")
    if result.refresh is not None:
        lines.append(
            f"Refresh from {result.refresh.previous_cycle_id}: "
            f"{len(result.refresh.cancelled_order_ids)} pending cancelled, "
            f"{len(result.refresh.close_position_tickets)} positions closed, "
            f"{len(result.refresh.kept_position_tickets)} kept"
        )
    return lines


def _metric(metrics: Mapping[str, object], key: str, default: str = "n/a") -> str:
    value = metrics.get(key)
    if value is None:
        return default
    if isinstance(value, dict):
        return str(value)
    if isinstance(value, float):
        return f"{value:,.2f}"
    return str(value)


def format_backtest(result: BacktestResult, *, detailed: bool = True) -> str:
    metrics = result.metrics
    display_timezone = str(
        (result.settings.get("data") or {}).get("display_timezone") or "Asia/Tehran"
    )
    start = format_user_datetime(result.start, display_timezone) if result.start else "N/A"
    end = format_user_datetime(result.end, display_timezone) if result.end else "N/A"
    lines = [
        f"Backtest {result.instrument}  {start} -> {end}  ({display_timezone})",
        f"Base candles: {result.bars}  ({_metric(metrics, 'years')} years)  "
        f"cycles: {_metric(metrics, 'cycles')}",
        "",
        "--- P/L ---",
        f"Initial balance        {_metric(metrics, 'initial_balance')}",
        f"Final balance          {_metric(metrics, 'final_balance')}",
        f"Gross P/L              {_metric(metrics, 'gross_profit')}",
        f"Total costs            {_metric(metrics, 'total_costs')}  "
        f"{metrics.get('cost_breakdown')}",
        f"Net P/L                {_metric(metrics, 'net_profit')}",
        f"Return                 {_metric(metrics, 'return_percent')} %",
        "",
        "--- Trades ---",
        f"Trades {_metric(metrics, 'trades')}  wins {_metric(metrics, 'wins')}  "
        f"losses {_metric(metrics, 'losses')}  breakeven {_metric(metrics, 'breakeven')}",
        f"Win rate               {_metric(metrics, 'win_rate')}",
        f"Average win / loss     {_metric(metrics, 'average_win')} / "
        f"{_metric(metrics, 'average_loss')}",
        f"Reward to risk         {_metric(metrics, 'reward_to_risk')}",
        f"Profit factor          {_metric(metrics, 'profit_factor')}",
        f"Largest win / loss     {_metric(metrics, 'largest_win')} / "
        f"{_metric(metrics, 'largest_loss')}",
        f"Consecutive wins/loss  {_metric(metrics, 'max_consecutive_wins')} / "
        f"{_metric(metrics, 'max_consecutive_losses')}",
        f"Average duration (h)   {_metric(metrics, 'average_duration_hours')}",
        f"Trades per year        {_metric(metrics, 'trades_per_year')}",
        "",
        "--- Risk ---",
        f"Max balance drawdown   {metrics.get('max_balance_drawdown')}",
        f"Max equity drawdown    {metrics.get('max_equity_drawdown')}",
        f"Ambiguous executions   {_metric(metrics, 'ambiguous_executions')}  "
        f"(rate {_metric(metrics, 'ambiguous_rate')})",
        "",
        "--- Activity ---",
        f"Candidates             {metrics.get('candidates')}",
        f"Orders                 {metrics.get('orders')}",
        f"Exits                  {metrics.get('exits_by_reason')}",
    ]
    if detailed:
        by_side = metrics.get("by_side") or {}
        lines.append("")
        lines.append("--- Long / short ---")
        for side, stats in by_side.items():  # type: ignore[union-attr]
            lines.append(f"  {side}: {stats}")
        reconciliation = metrics.get("reconciliation") or {}
        lines.append("")
        lines.append(f"Reconciliation: {reconciliation}")

    if result.trade_analysis:
        analysis = result.trade_analysis
        lines.append("")
        lines.append("--- Independent trade analysis (descriptive only) ---")
        lines.append(
            f"Analyzed closed trades: {analysis.get('trade_count', 0)}  "
            f"timezone: {analysis.get('timezone', display_timezone)}"
        )
        lines.append(f"Duration profile: {analysis.get('duration_seconds', {})}")
        lines.append(f"Execution flow: {analysis.get('execution_flow', {})}")
        lines.append(f"Quality flags: {analysis.get('quality_flags', {})}")
        for title, key in (
            ("By setup", "by_setup_kind"),
            ("By exit reason", "by_exit_reason"),
        ):
            grouped = analysis.get(key) or {}
            lines.append(f"{title}:")
            if isinstance(grouped, Mapping) and grouped:
                for name, stats in grouped.items():
                    lines.append(f"  {name}: {stats}")
            else:
                lines.append("  no closed trades")
        lines.append(
            "Analysis is read-only and does not change strategy parameters or decisions."
        )

    if result.missing_settings:
        lines.append("")
        lines.append("UNRESOLVED SETTINGS - these figures are not a strategy estimate:")
        for setting in result.missing_settings:
            lines.append(f"  - {setting}")
    if result.warnings:
        lines.append("")
        lines.append("Warnings:")
        for warning in result.warnings:
            lines.append(f"  - {warning}")
    return "\n".join(lines)


def format_data_report(report: Mapping[str, object]) -> str:
    lines = [
        f"Data source        {report.get('source')}",
        f"Instrument         {report.get('instrument')}",
        f"Inferred timeframe {report.get('timeframe')}",
        f"Price series       {report.get('price_series')}",
        f"First timestamp    {report.get('first_timestamp')}",
        f"Last timestamp     {report.get('last_timestamp')}",
        f"Total candles      {report.get('total_candles')}",
        f"Duration (days)    {round(float(report.get('duration_days') or 0), 2)}",
        "",
        f"Duplicate stamps   {report.get('duplicate_timestamps')}",
        f"Non-monotonic      {report.get('non_monotonic_pairs')}",
        f"Invalid OHLC       {report.get('invalid_ohlc_records')}",
        f"Zero-range candles {report.get('zero_range_candles')}",
        f"Weekend candles    {report.get('weekend_candles')}",
        f"Nominal step (s)   {report.get('nominal_step_seconds')}",
        f"Gaps               {report.get('gap_count')}",
        f"Missing bars (est) {report.get('missing_bars_estimate')}",
        f"Coverage (24x5)    {report.get('coverage_percent_24x5')} %",
        f"Price range        {report.get('price_range')}",
        "",
        "Weekday counts:",
        f"  {report.get('weekday_counts')}",
        "",
        "Largest gaps:",
    ]
    for gap in report.get("largest_gaps") or []:  # type: ignore[union-attr]
        lines.append(f"  {gap}")
    lines.append("")
    lines.append(f"Timestamp convention: {report.get('timestamp_convention')}")
    lines.append(
        f"Spread information available: {report.get('spread_information_available')}"
    )
    lines.append("")
    lines.append("Notes:")
    for note in report.get("notes") or []:  # type: ignore[union-attr]
        lines.append(f"  - {note}")
    return "\n".join(lines)


def format_state(state: BotState) -> str:
    lines = [
        f"Instrument: {state.instrument}",
        f"Cycle: {state.cycle_id}",
        f"Monthly period: {state.monthly_period}  Weekly period: {state.weekly_period}",
        f"Pending orders: {len(state.pending_orders)}",
        f"Open positions: {len(state.open_positions)}",
        f"Used lines: {len(state.used_lines)}",
        f"Candidates stored: {len(state.candidates)}",
        f"Updated at: {state.updated_at}",
    ]
    for order in state.pending_orders.values():
        lines.append(
            f"  pending {order.order_id} {order.side} {order.entry_price:.2f} "
            f"SL {order.stop_loss:.2f} TP {order.take_profit:.2f}"
        )
    for position in state.open_positions.values():
        lines.append(
            f"  position {position.ticket} {position.side} {position.entry_price:.2f} "
            f"SL {position.stop_loss:.2f} TP {position.take_profit:.2f}"
        )
    for key in sorted(state.used_lines):
        used = state.used_lines[key]
        line_id = used.get("line_id", key.split("|", 1)[0])
        side = used.get("side", key.split("|", 1)[-1] if "|" in key else "")
        lines.append(f"  used {line_id} ({side}) by {used.get('order_id')}")
    return "\n".join(lines)


def format_table(rows: Sequence[dict[str, object]], columns: Sequence[str]) -> str:
    if not rows:
        return "(no rows)"
    def cell(value: object) -> str:
        if value is None:
            return "n/a"
        if isinstance(value, float):
            return f"{value:.2f}"
        if isinstance(value, dict):
            return str(value.get("amount", value))
        return str(value)

    widths = {
        column: max(len(column), *(len(cell(row.get(column))) for row in rows))
        for column in columns
    }
    lines = [
        "  ".join(column.ljust(widths[column]) for column in columns),
        "  ".join("-" * widths[column] for column in columns),
    ]
    for row in rows:
        lines.append(
            "  ".join(cell(row.get(column)).ljust(widths[column]) for column in columns)
        )
    return "\n".join(lines)


def write_json_report(payload: dict[str, object], path: str | Path) -> Path:
    """Write a new report without ever overwriting an existing artifact.

    Historical reports are research evidence. Explicitly reusing an existing
    path must fail rather than silently replace the previous run.
    """
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    fd = os.open(target, flags, 0o666)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            json.dump(payload, handle, indent=2, sort_keys=True)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
    except BaseException:
        try:
            target.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    return target
