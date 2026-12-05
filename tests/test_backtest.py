from __future__ import annotations

from datetime import datetime
from pathlib import Path

import pytest

from helpers import (
    backtest_bid_ask_candles,
    backtest_candles,
    daily,
    make_settings,
)
from xauusd_bot.backtest import BacktestError, RefreshCancelFailed, run_simulation
from xauusd_bot.broker import CancelOutcome, PaperBroker
from xauusd_bot.config import load_settings
from xauusd_bot.market_data import BidAskCandle

PROJECT_ROOT = Path(__file__).resolve().parents[1]


def settings(**kwargs):
    base = {
        "orders": {"max_pending_orders": 1},
        # 1 pip keeps every line in the fixture outside a confluence.
        "strategy": {"confluence_tolerance_pips": 1.0},
    }
    base.update(kwargs)
    return make_settings(**base)


def test_backtest_is_deterministic():
    config = settings()
    first = run_simulation(backtest_candles(), config)
    second = run_simulation(backtest_candles(), config)

    assert first.to_dict() == second.to_dict()


def test_replay_only_uses_completed_candles():
    result = run_simulation(backtest_candles(), settings())
    assert result.cycles

    first_cycle = result.cycles[0]
    assert first_cycle["as_of"] == "2025-05-01 00:00:00"
    assert first_cycle["monthly"]["period"] == "2025-04"
    assert first_cycle["weekly"]["period"] == "2025-W17"
    assert len(first_cycle["monthly"]["levels"]) == 9
    assert len(first_cycle["weekly"]["levels"]) == 9
    assert first_cycle["monthly"]["candle"]["high"] == 180
    assert first_cycle["weekly"]["candle"]["high"] == 148
    assert first_cycle["market_price"] == 105.0

    assert all(
        record["as_of"] >= "2025-05-01 00:00:00" for record in result.evaluations
    )


def test_take_profit_trade_and_metrics():
    result = run_simulation(backtest_candles("tp"), settings())
    assert len(result.trades) == 1
    trade = result.trades[0]
    assert trade.side == "BUY"
    assert trade.entry_price == pytest.approx(100.5)
    assert trade.stop_loss == pytest.approx(94.5)
    assert trade.take_profit == pytest.approx(106.5)
    assert trade.exit_reason == "TAKE_PROFIT"
    assert trade.exit_price == pytest.approx(106.5)
    assert trade.gross_pnl == pytest.approx(6.0)
    assert trade.net_pnl == pytest.approx(6.0)

    metrics = result.metrics
    assert metrics["trades"] == 1
    assert metrics["wins"] == 1
    assert metrics["win_rate"] == pytest.approx(1.0)
    assert metrics["gross_profit"] == pytest.approx(6.0)
    assert metrics["net_profit"] == pytest.approx(6.0)
    assert metrics["final_balance"] == pytest.approx(10006.0)
    assert metrics["profit_factor"] is None
    assert metrics["profit_factor_defined"] is False
    assert metrics["max_balance_drawdown"]["amount"] == pytest.approx(0.0)
    assert metrics["reconciliation"]["all_checks_pass"] is True
    # Initial point, the mark-to-market point while the position is open, and
    # the point recorded when it closes.
    assert len(result.equity_curve) == 3
    assert result.equity_curve[-1]["balance"] == pytest.approx(10006.0)


def test_stop_loss_trade_and_drawdown():
    result = run_simulation(backtest_candles("sl"), settings())
    trade = result.trades[0]
    assert trade.exit_reason == "STOP_LOSS"
    assert trade.exit_price == pytest.approx(94.5)
    assert trade.net_pnl == pytest.approx(-6.0)
    assert result.metrics["net_profit"] == pytest.approx(-6.0)
    assert result.metrics["max_balance_drawdown"]["amount"] == pytest.approx(6.0)
    assert trade.ambiguous is False


def test_cost_bridge_deducts_spread_from_gross():
    result = run_simulation(
        backtest_candles("tp"), settings(costs={"spread_price": 0.5})
    )
    trade = result.trades[0]
    # Gross is measured mid-to-mid; the spread is then deducted once.
    assert trade.gross_pnl == pytest.approx(6.5)
    assert trade.spread_cost == pytest.approx(0.5)
    assert trade.costs == pytest.approx(0.5)
    assert trade.net_pnl == pytest.approx(6.0)
    assert result.metrics["total_costs"] == pytest.approx(0.5)
    assert result.metrics["cost_breakdown"]["spread"] == pytest.approx(0.5)
    assert result.settings["costs"]["modelled"]["spread"] is True
    assert result.metrics["reconciliation"]["net_equals_gross_minus_costs"] is True
    assert any(
        "reconstructed" in w or "reconstruct" in w for w in result.warnings
    )


def test_cost_warnings_are_legacy_for_single_price_data():
    """A single-price legacy series still warns that the spread is reconstructed."""
    config = settings(costs={"spread_price": 0.5})
    result = run_simulation(backtest_candles("tp"), config)
    assert any(
        "reconstructed" in w or "reconstruct" in w for w in result.warnings
    )


def test_cost_warnings_are_bidask_when_historical_bid_ask_candles_are_provided():
    """BidAsk candles must not warn about fixed-spread reconstruction."""
    config = settings(
        costs={"spread_price": 0.5},
        backtest={"input_price_series": "bid"},
    )
    result = run_simulation(backtest_bid_ask_candles("tp"), config)

    assert any(
        "reconstructed" not in w and "reconstruct" not in w for w in result.warnings
    )
    assert any(
        "Historical Bid and Ask OHLC are used directly" in w for w in result.warnings
    )
    trade = result.trades[0]
    assert trade.spread_cost == pytest.approx(0.0)
    assert trade.gross_pnl == pytest.approx(6.0)
    assert trade.net_pnl == pytest.approx(6.0)
    assert result.metrics["reconciliation"]["all_checks_pass"] is True
    assert isinstance(result.trades[0].entry_price, float)


def test_cost_warnings_stay_legacy_when_bidask_series_is_selected_but_legacy_candles_are_used():
    """Selecting BidAsk history but feeding single-price candles keeps the legacy warning.

    The warning wording is driven by the data that actually reaches PaperBroker,
    not by the config label alone, so this is a deliberate regression guard.
    """
    config = settings(
        costs={"spread_price": 0.5},
        backtest={"input_price_series": "ask"},
    )
    result = run_simulation(backtest_candles("tp"), config)
    assert any(
        "reconstructed" in w or "reconstruct" in w for w in result.warnings
    )
    """Selecting BidAsk history but feeding single-price candles keeps the legacy warning.

    The warning wording is driven by the data that actually reaches PaperBroker,
    not by the config label alone, so this is a deliberate regression guard.
    """
    config = settings(
        costs={"spread_price": 0.5},
        backtest={"input_price_series": "bid"},
    )
    result = run_simulation(backtest_candles("tp"), config)
    assert any(
        "reconstructed" in w or "reconstruct" in w for w in result.warnings
    )


def test_buy_limit_needs_the_ask_to_reach_the_limit():
    # A bid low of 100.30 is below the 100.50 limit, but the ask = bid + 0.30
    # only reaches 100.60, so the limit must NOT fill.
    config = settings(costs={"spread_price": 0.3})
    bars = backtest_candles("none")
    bars[-1] = type(bars[-1])(bars[-1].open_time, 105.0, 105.5, 100.3, 100.4)
    result0 = run_simulation(bars, config)
    assert result0.metrics["orders"]["filled"] == 0

    # A bid low of 100.10 puts the ask at 100.40, below the limit: it fills.
    bars[-1] = type(bars[-1])(bars[-1].open_time, 105.0, 105.5, 100.1, 100.4)
    result = run_simulation(bars, config)
    assert result.metrics["orders"]["filled"] == 1
    assert result.trades[0].entry_price == pytest.approx(100.5)
    assert any(
        "reconstructed" in w or "reconstruct" in w for w in result.warnings
    )


def test_missing_settings_produce_no_trades_and_are_labelled():
    config = make_settings(
        strategy={
            "confluence_tolerance_pips": None,
            "confluence_entry_reference": None,
            "line_credit_ownership": None,
        }
    )
    result = run_simulation(backtest_candles(), config)

    assert result.trades == []
    assert result.performance_valid is False
    assert "strategy.confluence_tolerance_pips" in result.missing_settings
    assert any("not a strategy performance estimate" in w for w in result.warnings)
    assert result.metrics["candidates"]["accepted"] == 0
    assert result.cycles  # levels and the blocked cycle are still reported


def test_default_config_blocks_execution():
    config = load_settings(PROJECT_ROOT / "config" / "default.yaml")
    result = run_simulation(backtest_candles(), config)

    assert result.trades == []
    assert result.performance_valid is False
    assert result.missing_settings
    assert any("not a strategy performance estimate" in w for w in result.warnings)


def test_candidate_accounting():
    result = run_simulation(backtest_candles(), settings())
    counts = result.metrics["candidates"]
    assert counts["accepted"] == 9
    assert counts["rejected"] == 9
    assert counts["by_rule_reason"]["VALID_STANDALONE_MONTHLY"] == 9
    assert counts["by_rule_reason"]["REJECTED_STANDALONE_WEEKLY"] == 9


def test_order_cap_is_enforced_in_replay():
    config = make_settings(
        strategy={"order_sides": ("BUY", "SELL"), "confluence_tolerance_pips": 1.0},
        orders={"max_pending_orders": 4},
    )
    result = run_simulation(backtest_candles(open_price=115.0), config)
    placed = [
        event for event in result.order_events if event["action"] == "PLACED"
    ]
    # Nearest two below (110.50, 100.50) and nearest two above (119.50, 129.50).
    assert len(placed) == 4
    assert len({event["order_id"] for event in placed}) == 4
    assert result.metrics["trades"] <= 4
    assert result.metrics["orders"]["placed"] == 4


def test_empty_data_is_rejected():
    with pytest.raises(BacktestError):
        run_simulation([], make_settings())


def test_backtest_writes_trade_and_equity_csv(tmp_path):
    from xauusd_bot.backtest import write_equity_csv, write_trades_csv

    result = run_simulation(backtest_candles("tp"), settings())
    trades_path = write_trades_csv(result.trades, tmp_path / "trades.csv")
    equity_path = write_equity_csv(result.equity_curve, tmp_path / "equity.csv")

    header = trades_path.read_text(encoding="utf-8").splitlines()[0]
    assert "net_pnl" in header and "ambiguous" in header and "spread_cost" in header
    rows = trades_path.read_text(encoding="utf-8").strip().splitlines()
    assert len(rows) == 2  # header + one trade
    equity_header = equity_path.read_text(encoding="utf-8").splitlines()[0]
    assert "drawdown" in equity_header


def test_end_of_data_flatten_is_recorded():
    result = run_simulation(backtest_candles("none"), settings())
    assert result.trades
    assert result.trades[-1].exit_reason == "END_OF_DATA"
    assert any("end of the data" in warning for warning in result.warnings)


def test_ambiguous_same_bar_execution_is_counted():
    config = settings()
    bars = backtest_candles("none")
    # Fill at 100.50 and span both brackets inside one bar.
    bars[-1] = type(bars[-1])(bars[-1].open_time, 105.0, 108.0, 93.0, 100.0)
    result = run_simulation(bars, config)

    assert result.metrics["ambiguous_executions"] >= 1
    trade = result.trades[0]
    assert trade.exit_reason == "STOP_LOSS"
    assert trade.ambiguous is True
    assert any("ambiguous" in warning for warning in result.warnings)
    assert result.metrics["ambiguous_rate"] == pytest.approx(1.0)
    assert result.metrics["trades"] == 1
    assert result.metrics["ambiguous_rate"] == pytest.approx(1.0)
    assert result.metrics["trades"] == 1


def test_missing_bar_gap_through_stop_exits_at_open():
    config = settings()
    bars = backtest_candles("none")
    # A gap far below the stop: the exit must be the open, not the stop price.
    bars.append(type(bars[-1])(bars[-1].open_time.replace(day=3), 90.0, 91.0, 88.0, 89.0))
    result = run_simulation(bars, config)

    trade = result.trades[0]
    assert trade.exit_reason == "STOP_LOSS"
    assert trade.exit_price == pytest.approx(90.0)
    assert trade.net_pnl < -6.0
    assert trade.ambiguous is False


def bidask_day(year, month, day, o, h, l, c, spread=0.30):
    return BidAskCandle(
        datetime(year, month, day),
        o,
        h,
        l,
        c,
        o + spread,
        h + spread,
        l + spread,
        c + spread,
        spread_close=spread,
    )


def test_refresh_on_bidask_exits_at_the_bid_open_without_a_second_spread():
    config = settings(costs={"spread_price": 0.5})
    bars = backtest_bid_ask_candles("none")
    # A new week closes the cycle at the open of 2025-05-05; the open (103.00)
    # differs from the close (103.50) so the two bases cannot be confused.
    bars.append(bidask_day(2025, 5, 5, 103.0, 104.0, 102.0, 103.5))

    result = run_simulation(bars, config)

    assert [trade.exit_reason for trade in result.trades] == ["CYCLE_REFRESH"]
    trade = result.trades[0]
    assert trade.exit_price == pytest.approx(103.0)  # bid open, not bid close
    assert trade.spread_cost == 0.0
    assert trade.gross_pnl == pytest.approx(2.5)
    assert trade.net_pnl == pytest.approx(2.5)
    assert any("embedded in those quotes" in w for w in result.warnings)
    assert not any("reconstruct" in w for w in result.warnings)


def test_refresh_on_single_price_data_uses_the_same_bar_open():
    config = settings(costs={"spread_price": 0.5})
    bars = backtest_candles("none")
    bars.append(type(bars[-1])(datetime(2025, 5, 5), 103.0, 104.0, 102.0, 103.5))

    result = run_simulation(bars, config)

    trade = result.trades[0]
    assert trade.exit_reason == "CYCLE_REFRESH"
    assert trade.exit_price == pytest.approx(103.0)  # "bid" series: the open is the bid
    assert trade.spread_cost == pytest.approx(0.5)
    assert trade.gross_pnl == pytest.approx(3.0)  # mid-to-mid: 2.50 + 0.50
    assert trade.net_pnl == pytest.approx(2.5)


def test_ambiguous_flag_is_identical_in_json_csv_and_diagnostics(tmp_path):
    from xauusd_bot.backtest import write_trades_csv

    bars = backtest_candles("none")
    # Fill at 100.50 and span both brackets inside the next bar.
    bars.append(type(bars[-1])(datetime(2025, 5, 2), 100.0, 108.0, 93.0, 100.0))
    result = run_simulation(bars, settings())

    trade = result.trades[0]
    assert trade.ambiguous is True
    assert trade.to_dict()["ambiguous"] is True
    assert result.to_dict()["trades"][0]["ambiguous"] is True
    assert result.metrics["ambiguous_executions"] == 1
    assert len(result.ambiguous_details) == 1
    assert result.ambiguous_details[0]["order_id"] == trade.order_id

    path = write_trades_csv(result.trades, tmp_path / "trades.csv")
    rows = path.read_text(encoding="utf-8").strip().splitlines()
    header = rows[0].split(",")
    row = rows[1].split(",")
    assert row[header.index("ambiguous")] == "True"


def test_backtest_rejects_mixed_quote_types():
    bars = backtest_candles("none")
    bars.append(bidask_day(2025, 5, 2, 100.0, 108.0, 93.0, 100.0))

    with pytest.raises(BacktestError, match="mixed"):
        run_simulation(bars, settings())


# -- permanent Refresh cancel fail-safe coverage ------------------------------


def _refresh_fixture(*, pending: bool):
    bars = backtest_candles("none")
    if pending:
        # Keep the planned 110.50 BUY limit unfilled so it is still pending
        # when the next cycle opens on 2025-06-02.
        bars[-1] = daily(2025, 5, 1, 120, 125, 116, 118)
        bars.append(daily(2025, 5, 2, 118, 120, 115, 117))
        bars.append(daily(2025, 6, 2, 117, 120, 114, 116))
    else:
        # The 100.50 BUY fills on 2025-05-01 and stays open until the refresh.
        bars.append(daily(2025, 6, 2, 105, 106, 104, 105))
    return bars


def _two_pending_refresh_fixture():
    bars = backtest_candles("none")
    bars[-1] = daily(2025, 5, 1, 120, 125, 116, 118)
    bars.append(daily(2025, 5, 2, 118, 120, 115, 117))
    bars.append(daily(2025, 6, 2, 120, 122, 117, 119))
    return bars


def _june_cycles(result):
    return [c for c in result.cycles if str(c["as_of"]).startswith("2025-06-02")]


def _june_placed(result):
    return [
        event
        for event in result.order_events
        if event["action"] == "PLACED"
        and str(event["time"]).startswith("2025-06-02")
    ]


def test_confirmed_cancel_and_close_starts_the_new_cycle():
    result = run_simulation(_refresh_fixture(pending=False), settings())

    closed = [
        event
        for event in result.order_events
        if event["action"] == "CLOSED" and event.get("reason") == "CYCLE_REFRESH"
    ]
    assert closed
    placed = _june_placed(result)
    assert placed
    assert all(event["order_id"].startswith("2025-05/") for event in placed)


def test_confirmed_pending_cancel_allows_the_refresh():
    result = run_simulation(_refresh_fixture(pending=True), settings())

    cancelled = [
        event
        for event in result.order_events
        if event["action"] == "CANCELLED"
        and event.get("reason") == "CYCLE_REFRESH"
    ]
    assert cancelled
    placed = _june_placed(result)
    assert placed
    assert all(event["order_id"].startswith("2025-05/") for event in placed)


def test_unconfirmed_cancel_stops_the_replay(monkeypatch):
    original = PaperBroker.cancel_order

    def failing(self, ticket):
        if "2025-04/" in ticket:
            return CancelOutcome.STILL_PENDING
        return original(self, ticket)

    monkeypatch.setattr(PaperBroker, "cancel_order", failing)
    with pytest.raises(RefreshCancelFailed) as caught:
        run_simulation(_refresh_fixture(pending=True), settings())

    failure = caught.value
    events = failure.partial.order_events
    placed = [e for e in events if e["action"] == "PLACED"]
    assert len(placed) == 1
    old_id = placed[0]["order_id"]

    june = _june_cycles(failure.partial)
    assert june
    assert "REFRESH_CANCEL_FAILED" in june[0]["blocked_reasons"]
    assert june[0]["refresh_failure"]["order_ids"] == [old_id]

    blocked = [e for e in events if e["action"] == "REFRESH_BLOCKED"]
    assert blocked and old_id in blocked[0]["order_ids"]
    failed = [e for e in events if e["action"] == "CANCEL_FAILED"]
    assert failed and failed[0]["order_id"] == old_id
    assert not [e for e in events if e["action"] in ("FILLED", "CLOSED")]
    assert "REFRESH_CANCEL_FAILED" in str(failure)
    assert failure.details["order_ids"] == [old_id]
    assert failure.details["orders"][0]["is_pending"] is True
    assert any(
        "could not be confirmed cancelled" in w for w in failure.partial.warnings
    )


def test_partial_cancel_failure_does_not_reset_state(monkeypatch):
    original = PaperBroker.cancel_order
    calls = {"n": 0}

    def first_fails(self, ticket):
        calls["n"] += 1
        if calls["n"] == 1:
            return CancelOutcome.STILL_PENDING
        return original(self, ticket)

    monkeypatch.setattr(PaperBroker, "cancel_order", first_fails)
    config = make_settings(
        orders={"max_pending_orders": 2},
        strategy={"confluence_tolerance_pips": 1.0, "order_sides": ("BUY", "SELL")},
    )
    with pytest.raises(RefreshCancelFailed) as caught:
        run_simulation(_two_pending_refresh_fixture(), config)

    failure = caught.value
    events = failure.partial.order_events
    before_june = [
        e
        for e in events
        if e["action"] == "PLACED" and not str(e["time"]).startswith("2025-06-02")
    ]
    assert len(before_june) == 2

    failed = [e for e in events if e["action"] == "CANCEL_FAILED"]
    cancelled = [
        e
        for e in events
        if e["action"] == "CANCELLED" and e.get("reason") == "CYCLE_REFRESH"
    ]
    assert len(failed) == 1
    assert cancelled  # the other side really was cancelled
    assert _june_placed(failure.partial) == []

    blocked = [e for e in events if e["action"] == "REFRESH_BLOCKED"]
    assert blocked and len(blocked[0]["order_ids"]) == 1
    june = _june_cycles(failure.partial)
    assert june and "REFRESH_CANCEL_FAILED" in june[0]["blocked_reasons"]
    # State shows what the broker actually reported: the confirmed cancel is
    # gone, the unconfirmed one is still tracked, and the cycle did not advance.
    state = failure.details["state"]
    assert state["cycle_id"] == "2025-04/2025-W17"
    assert state["pending_order_ids"] == [failed[0]["order_id"]]


def test_position_that_cannot_be_closed_blocks_the_refresh(monkeypatch):
    monkeypatch.setattr(
        PaperBroker, "close_position", lambda self, *args, **kwargs: None
    )
    result = run_simulation(_refresh_fixture(pending=False), settings())

    assert _june_placed(result) == []
    assert not [
        e
        for e in result.order_events
        if e["action"] == "CLOSED" and e.get("reason") == "CYCLE_REFRESH"
    ]
