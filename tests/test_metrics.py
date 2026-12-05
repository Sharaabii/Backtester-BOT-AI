from __future__ import annotations

from datetime import datetime, timedelta

import pytest

from xauusd_bot.broker import ClosedTrade
from xauusd_bot.metrics import compute_metrics

START = datetime(2025, 1, 1, 9, 0)


def trade(
    net: float,
    *,
    side: str = "BUY",
    minutes: int = 60,
    spread: float = 0.0,
    commission: float = 0.0,
    exit_time: datetime | None = None,
) -> ClosedTrade:
    exit_at = exit_time or (START + timedelta(minutes=minutes))
    spread_cost = spread
    costs = spread_cost + commission
    return ClosedTrade(
        order_id=f"o-{net}-{minutes}",
        ticket="t",
        kind="STANDALONE_MONTHLY",
        candidate_key="k",
        side=side,
        lot_size=0.01,
        entry_price=100.0,
        stop_loss=94.0,
        take_profit=106.0,
        entry_time=START,
        exit_time=exit_at,
        exit_price=100.0 + net,
        exit_reason="TAKE_PROFIT" if net > 0 else "STOP_LOSS",
        gross_pnl=net + costs,
        costs=costs,
        net_pnl=net,
        spread_cost=spread_cost,
        commission=commission,
    )


def curve(*values: float) -> list[dict[str, object]]:
    return [
        {"time": f"2025-01-01 00:0{index}:00", "balance": value, "equity": value}
        for index, value in enumerate(values)
    ]


def test_max_drawdown_uses_equity_peaks():
    metrics = compute_metrics([], 10_000, curve(10_000, 10_200, 9_800, 10_100))
    assert metrics["max_balance_drawdown"]["amount"] == pytest.approx(400.0)
    assert metrics["max_balance_drawdown"]["percent"] == pytest.approx(3.9216, rel=1e-3)


def test_drawdown_is_zero_for_a_monotonic_curve():
    metrics = compute_metrics([], 10_000, curve(10_000, 10_050, 10_100))
    assert metrics["max_balance_drawdown"]["amount"] == pytest.approx(0.0)


def test_win_loss_breakeven_classification_and_streaks():
    trades = [trade(6), trade(6), trade(-6), trade(-6), trade(-6), trade(6), trade(0)]
    metrics = compute_metrics(trades, 10_000, curve(10_000, 10_000))

    assert metrics["trades"] == 7
    assert metrics["wins"] == 3
    assert metrics["losses"] == 3
    assert metrics["breakeven"] == 1
    assert metrics["max_consecutive_wins"] == 2
    assert metrics["max_consecutive_losses"] == 3
    assert metrics["trades"] == (
        metrics["wins"] + metrics["losses"] + metrics["breakeven"]
    )


def test_profit_factor_and_reward_to_risk():
    metrics = compute_metrics([trade(6), trade(-6)], 10_000, curve(10_000, 10_000))
    assert metrics["profit_factor"] == pytest.approx(1.0)
    assert metrics["reward_to_risk"] == pytest.approx(1.0)

    winner = compute_metrics([trade(9), trade(-3)], 10_000, curve(10_000, 10_000))
    assert winner["profit_factor"] == pytest.approx(3.0)
    assert winner["reward_to_risk"] == pytest.approx(3.0)


def test_side_and_period_breakdowns():
    trades = [
        trade(6, side="BUY"),
        trade(-6, side="BUY"),
        trade(6, side="SELL"),
        trade(6, side="SELL", exit_time=datetime(2026, 2, 3, 9, 0)),
    ]
    metrics = compute_metrics(trades, 10_000, curve(10_000, 10_012))

    assert metrics["by_side"]["BUY"]["trades"] == 2
    assert metrics["by_side"]["SELL"]["trades"] == 2
    assert metrics["by_side"]["SELL"]["net_pnl"] == pytest.approx(12.0)
    assert metrics["monthly"]["2025-01"]["trades"] == 3
    assert metrics["monthly"]["2026-02"]["net_pnl"] == pytest.approx(6.0)
    assert metrics["annual"]["2025"]["net_pnl"] == pytest.approx(6.0)
    assert metrics["annual"]["2026"]["net_pnl"] == pytest.approx(6.0)


def test_reconciliation_proves_the_trade_log_adds_up():
    trades = [trade(6, spread=0.3, commission=0.07), trade(-6, spread=0.3)]
    metrics = compute_metrics(
        trades, 10_000, curve(10_000, 10_005.93, 9_999.63)
    )

    reconciliation = metrics["reconciliation"]
    assert reconciliation["all_checks_pass"] is True
    assert reconciliation["trades_match_outcomes"] is True
    assert reconciliation["net_equals_gross_minus_costs"] is True
    assert metrics["total_costs"] == pytest.approx(0.67)
    assert metrics["net_profit"] == pytest.approx(0.0)
    assert metrics["final_balance"] == pytest.approx(10_000)


def test_average_duration_and_extremes():
    trades = [trade(6, minutes=60), trade(-9, minutes=180)]
    metrics = compute_metrics(trades, 10_000, curve(10_000, 10_006, 9_997))

    assert metrics["largest_win"] == pytest.approx(6.0)
    assert metrics["largest_loss"] == pytest.approx(-9.0)
    assert metrics["average_duration_hours"] == pytest.approx(2.0)
    assert metrics["average_win"] == pytest.approx(6.0)
    assert metrics["average_loss"] == pytest.approx(-9.0)


def test_empty_trade_log_reports_none_not_zero():
    metrics = compute_metrics([], 10_000, curve(10_000))
    assert metrics["trades"] == 0
    assert metrics["win_rate"] is None
    assert metrics["profit_factor"] is None
    assert metrics["final_balance"] == pytest.approx(10_000)
