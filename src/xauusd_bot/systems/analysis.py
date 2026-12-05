"""Post-execution trade analysis that cannot influence strategy decisions."""

from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import datetime, timezone
from statistics import median
from typing import Mapping, Sequence
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from ..broker import ClosedTrade


def _round(value: float | None, digits: int = 6) -> float | None:
    return None if value is None else round(value, digits)


def _trade_group(trades: Sequence[ClosedTrade]) -> dict[str, object]:
    net = [trade.net_pnl for trade in trades]
    wins = [value for value in net if value > 0]
    losses = [value for value in net if value < 0]
    gross = sum(trade.gross_pnl for trade in trades)
    costs = sum(trade.costs for trade in trades)
    gross_wins = sum(wins)
    gross_losses = abs(sum(losses))
    durations = [trade.duration_seconds for trade in trades]
    return {
        "trades": len(trades),
        "wins": len(wins),
        "losses": len(losses),
        "breakeven": sum(1 for value in net if value == 0),
        "win_rate": _round(len(wins) / len(trades), 4) if trades else None,
        "gross_pnl": _round(gross),
        "costs": _round(costs),
        "net_pnl": _round(sum(net)),
        "profit_factor": _round(gross_wins / gross_losses, 4) if gross_losses else None,
        "average_net_pnl": _round(sum(net) / len(trades)) if trades else None,
        "average_duration_seconds": _round(sum(durations) / len(durations), 3) if durations else None,
    }


def _group_by(
    trades: Sequence[ClosedTrade], key,
) -> dict[str, dict[str, object]]:
    grouped: dict[str, list[ClosedTrade]] = defaultdict(list)
    for trade in trades:
        grouped[str(key(trade) or "UNSPECIFIED")].append(trade)
    return {name: _trade_group(grouped[name]) for name in sorted(grouped)}


def _aware_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


@dataclass(frozen=True)
class TradeAnalysisReport:
    """Descriptive facts derived from closed trades and the execution event log."""

    report_version: str
    timezone: str
    trade_count: int
    overall: Mapping[str, object]
    by_side: Mapping[str, Mapping[str, object]]
    by_setup_kind: Mapping[str, Mapping[str, object]]
    by_exit_reason: Mapping[str, Mapping[str, object]]
    by_monthly_line: Mapping[str, Mapping[str, object]]
    by_weekly_line: Mapping[str, Mapping[str, object]]
    by_exit_hour: Mapping[str, Mapping[str, object]]
    by_exit_weekday: Mapping[str, Mapping[str, object]]
    duration_seconds: Mapping[str, object]
    execution_flow: Mapping[str, int]
    quality_flags: Mapping[str, int]
    scope: str = "closed trade records and execution event log only"
    strategy_feedback_enabled: bool = False

    def to_dict(self) -> dict[str, object]:
        return {
            "report_version": self.report_version,
            "timezone": self.timezone,
            "trade_count": self.trade_count,
            "overall": dict(self.overall),
            "by_side": {key: dict(value) for key, value in self.by_side.items()},
            "by_setup_kind": {key: dict(value) for key, value in self.by_setup_kind.items()},
            "by_exit_reason": {key: dict(value) for key, value in self.by_exit_reason.items()},
            "by_monthly_line": {key: dict(value) for key, value in self.by_monthly_line.items()},
            "by_weekly_line": {key: dict(value) for key, value in self.by_weekly_line.items()},
            "by_exit_hour": {key: dict(value) for key, value in self.by_exit_hour.items()},
            "by_exit_weekday": {key: dict(value) for key, value in self.by_exit_weekday.items()},
            "duration_seconds": dict(self.duration_seconds),
            "execution_flow": dict(self.execution_flow),
            "quality_flags": dict(self.quality_flags),
            "scope": self.scope,
            "strategy_feedback_enabled": self.strategy_feedback_enabled,
        }


class TradeAnalysisSystem:
    """Analyze completed trade records after execution; never feeds back to trading."""

    def __init__(self, display_timezone: str = "Asia/Tehran") -> None:
        try:
            self.zone = ZoneInfo(display_timezone)
        except ZoneInfoNotFoundError as exc:
            raise ValueError(f"unknown analysis timezone: {display_timezone}") from exc
        self.display_timezone = display_timezone

    def analyze(
        self,
        trades: Sequence[ClosedTrade],
        execution_events: Sequence[Mapping[str, object]] = (),
    ) -> TradeAnalysisReport:
        trade_list = tuple(trades)
        local_exits = [(_aware_utc(trade.exit_time).astimezone(self.zone), trade) for trade in trade_list]
        duration_values = [trade.duration_seconds for trade in trade_list]
        duration = {
            "average": _round(sum(duration_values) / len(duration_values), 3) if duration_values else None,
            "median": _round(float(median(duration_values)), 3) if duration_values else None,
            "minimum": _round(min(duration_values), 3) if duration_values else None,
            "maximum": _round(max(duration_values), 3) if duration_values else None,
        }
        hourly: dict[str, list[ClosedTrade]] = defaultdict(list)
        weekday: dict[str, list[ClosedTrade]] = defaultdict(list)
        for local_time, trade in local_exits:
            hourly[f"{local_time.hour:02d}:00"].append(trade)
            weekday[local_time.strftime("%A")].append(trade)

        flow = Counter(str(event.get("action", "UNKNOWN")).upper() for event in execution_events)
        actions = ("PLACED", "FILLED", "CANCELLED", "CLOSED", "SESSION_FLAT", "EOD_NO_EXPOSURE")
        execution_flow = {action.lower(): int(flow.get(action, 0)) for action in actions}

        quality_flags = {
            "ambiguous_trades": sum(1 for trade in trade_list if trade.ambiguous),
            "entry_candle_exits": sum(1 for trade in trade_list if trade.entry_candle_exit),
            "trades_without_reference_price": sum(1 for trade in trade_list if trade.reference_price is None),
            "trades_without_cycle_id": sum(1 for trade in trade_list if not trade.cycle_id),
        }

        return TradeAnalysisReport(
            report_version="trade_analysis_v1",
            timezone=self.display_timezone,
            trade_count=len(trade_list),
            overall=_trade_group(trade_list),
            by_side=_group_by(trade_list, lambda trade: trade.side),
            by_setup_kind=_group_by(trade_list, lambda trade: trade.kind),
            by_exit_reason=_group_by(trade_list, lambda trade: trade.exit_reason),
            by_monthly_line=_group_by(trade_list, lambda trade: trade.monthly_level_id),
            by_weekly_line=_group_by(trade_list, lambda trade: trade.weekly_level_id),
            by_exit_hour={key: _trade_group(value) for key, value in sorted(hourly.items())},
            by_exit_weekday={key: _trade_group(value) for key, value in sorted(weekday.items())},
            duration_seconds=duration,
            execution_flow=execution_flow,
            quality_flags=quality_flags,
        )
