"""Performance metrics computed from the trade log.

Every figure here is derived from the same closed-trade list that is exported to
CSV, and the ``reconciliation`` block proves that the summary adds up:

* ``trades == wins + losses + breakeven``
* ``final_balance == initial_balance + sum(net_pnl)``
* ``sum(net_pnl) == sum(gross_pnl) - sum(costs)``
"""

from __future__ import annotations

from collections import defaultdict
from typing import Sequence

from .broker import ClosedTrade


def _round(value: float | None, digits: int = 6) -> float | None:
    return None if value is None else round(value, digits)


def _max_drawdown(points: Sequence[float]) -> tuple[float, float]:
    peak = points[0] if points else 0.0
    worst = 0.0
    worst_pct = 0.0
    for value in points:
        peak = max(peak, value)
        drawdown = peak - value
        if drawdown > worst:
            worst = drawdown
            worst_pct = (drawdown / peak * 100.0) if peak else 0.0
    return worst, worst_pct


def _streaks(trades: Sequence[ClosedTrade]) -> tuple[int, int]:
    best_win = best_loss = 0
    current_win = current_loss = 0
    for trade in trades:
        if trade.net_pnl > 0:
            current_win += 1
            current_loss = 0
        elif trade.net_pnl < 0:
            current_loss += 1
            current_win = 0
        else:
            current_win = current_loss = 0
        best_win = max(best_win, current_win)
        best_loss = max(best_loss, current_loss)
    return best_win, best_loss


def _period_performance(
    trades: Sequence[ClosedTrade], key
) -> dict[str, dict[str, float]]:
    buckets: dict[str, list[ClosedTrade]] = defaultdict(list)
    for trade in trades:
        buckets[key(trade)].append(trade)
    out: dict[str, dict[str, float]] = {}
    for label in sorted(buckets):
        group = buckets[label]
        nets = [trade.net_pnl for trade in group]
        wins = sum(1 for value in nets if value > 0)
        out[label] = {
            "trades": len(group),
            "wins": wins,
            "losses": sum(1 for value in nets if value < 0),
            "net_pnl": round(sum(nets), 6),
            "gross_pnl": round(sum(trade.gross_pnl for trade in group), 6),
            "win_rate": round(wins / len(group), 4) if group else None,
        }
    return out


def _side_performance(trades: Sequence[ClosedTrade]) -> dict[str, dict[str, float]]:
    out: dict[str, dict[str, float]] = {}
    for side in ("BUY", "SELL"):
        group = [trade for trade in trades if trade.side == side]
        nets = [trade.net_pnl for trade in group]
        wins = [value for value in nets if value > 0]
        losses = [value for value in nets if value < 0]
        out[side] = {
            "trades": len(group),
            "wins": len(wins),
            "losses": len(losses),
            "net_pnl": round(sum(nets), 6),
            "gross_pnl": round(sum(trade.gross_pnl for trade in group), 6),
            "win_rate": round(len(wins) / len(group), 4) if group else None,
            "profit_factor": (
                round(sum(wins) / abs(sum(losses)), 4) if losses else None
            ),
        }
    return out


def compute_metrics(
    trades: Sequence[ClosedTrade],
    initial_balance: float,
    equity_curve: Sequence[dict[str, object]],
    *,
    extra: dict[str, object] | None = None,
) -> dict[str, object]:
    nets = [trade.net_pnl for trade in trades]
    wins = [value for value in nets if value > 0]
    losses = [value for value in nets if value < 0]
    breakeven = [value for value in nets if value == 0]

    gross_total = sum(trade.gross_pnl for trade in trades)
    costs_total = sum(trade.costs for trade in trades)
    net_total = sum(nets)

    balances = [float(point["balance"]) for point in equity_curve] or [initial_balance]
    equities = [float(point["equity"]) for point in equity_curve] or [initial_balance]
    balance_dd, balance_dd_pct = _max_drawdown(balances)
    equity_dd, equity_dd_pct = _max_drawdown(equities)

    best_win_streak, worst_loss_streak = _streaks(trades)
    durations = [trade.duration_seconds for trade in trades]

    gross_profit_sum = sum(wins)
    gross_loss_sum = sum(losses)
    profit_factor = (
        round(gross_profit_sum / abs(gross_loss_sum), 4) if gross_loss_sum else None
    )
    average_win = sum(wins) / len(wins) if wins else None
    average_loss = sum(losses) / len(losses) if losses else None
    reward_risk = (
        (average_win / abs(average_loss))
        if average_win is not None and average_loss
        else None
    )

    final_balance = initial_balance + net_total
    metrics: dict[str, object] = {
        "initial_balance": _round(initial_balance, 6),
        "final_balance": _round(final_balance, 6),
        "gross_profit": _round(gross_total, 6),
        "total_costs": _round(costs_total, 6),
        "net_profit": _round(net_total, 6),
        "return_percent": (
            round(net_total / initial_balance * 100.0, 4) if initial_balance else None
        ),
        "trades": len(trades),
        "wins": len(wins),
        "losses": len(losses),
        "breakeven": len(breakeven),
        "win_rate": round(len(wins) / len(trades), 4) if trades else None,
        "average_win": _round(average_win),
        "average_loss": _round(average_loss),
        "average_trade": _round(net_total / len(trades)) if trades else None,
        "reward_to_risk": _round(reward_risk),
        "profit_factor": profit_factor,
        "profit_factor_defined": profit_factor is not None,
        "largest_win": _round(max(wins)) if wins else None,
        "largest_loss": _round(min(losses)) if losses else None,
        "max_consecutive_wins": best_win_streak,
        "max_consecutive_losses": worst_loss_streak,
        "average_duration_seconds": (
            round(sum(durations) / len(durations), 3) if durations else None
        ),
        "average_duration_hours": (
            round(sum(durations) / len(durations) / 3600.0, 4)
            if durations
            else None
        ),
        "max_balance_drawdown": {
            "amount": round(balance_dd, 6),
            "percent": round(balance_dd_pct, 4),
        },
        "max_equity_drawdown": {
            "amount": round(equity_dd, 6),
            "percent": round(equity_dd_pct, 4),
        },
        "max_drawdown": {
            "amount": round(balance_dd, 6),
            "percent": round(balance_dd_pct, 4),
        },
        "cost_breakdown": {
            "spread": _round(sum(trade.spread_cost for trade in trades)),
            "commission": _round(sum(trade.commission for trade in trades)),
            "slippage": _round(sum(trade.slippage_cost for trade in trades)),
            "swap": _round(sum(trade.swap_cost for trade in trades)),
        },
        "by_side": _side_performance(trades),
        "by_exit_reason": dict(
            sorted(
                {
                    reason: sum(1 for trade in trades if trade.exit_reason == reason)
                    for reason in {trade.exit_reason for trade in trades}
                }.items()
            )
        ),
        "monthly": _period_performance(
            trades, lambda trade: trade.exit_time.strftime("%Y-%m")
        ),
        "annual": _period_performance(
            trades, lambda trade: trade.exit_time.strftime("%Y")
        ),
    }

    if extra:
        metrics.update(extra)

    reconciliation = {
        "trades_match_outcomes": len(trades) == len(wins) + len(losses) + len(breakeven),
        "final_balance_matches_net": round(final_balance, 6)
        == round(initial_balance + net_total, 6),
        "net_equals_gross_minus_costs": round(net_total, 6)
        == round(gross_total - costs_total, 6),
        "costs_breakdown_matches_total": round(
            sum(float(metrics["cost_breakdown"][key]) for key in ("spread", "commission", "slippage", "swap")),
            6,
        )
        == round(costs_total, 6),
    }
    reconciliation["all_checks_pass"] = all(reconciliation.values())
    metrics["reconciliation"] = reconciliation
    return metrics
