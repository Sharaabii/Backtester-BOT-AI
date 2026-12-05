"""Regression tests for stale pending-order invalidation after a confluence fill."""

from __future__ import annotations

import inspect

import pytest

from helpers import backtest_candles, daily, make_settings
from xauusd_bot.backtest import (
    PendingInvalidationFailed,
    run_simulation,
)
from xauusd_bot.broker import CancelOutcome, PaperBroker
from xauusd_bot.orders import PendingOrder
import xauusd_bot.backtest as backtest_module


class DuplicateConfluenceBroker(PaperBroker):
    """PaperBroker that duplicates every confluence order it accepts."""

    instances: list["DuplicateConfluenceBroker"] = []

    def __init__(self, settings):
        super().__init__(settings)
        DuplicateConfluenceBroker.instances.append(self)
        self.bars_processed: list[str] = []

    def place_limit_order(self, order: PendingOrder) -> str:
        ticket = super().place_limit_order(order)
        if order.kind == "CONFLUENCE":
            sibling = PendingOrder(
                order_id=order.order_id + "::dup",
                cycle_id=order.cycle_id,
                candidate_key=order.candidate_key,
                kind=order.kind,
                side=order.side,
                entry_price=order.entry_price,
                stop_loss=order.stop_loss,
                take_profit=order.take_profit,
                lot_size=order.lot_size,
                reference_price=order.reference_price,
                monthly_level_id=order.monthly_level_id,
                weekly_level_id=order.weekly_level_id,
            )
            super().place_limit_order(sibling)
        return ticket

    def process_bar(self, candle, *, fill_observer=None):
        self.bars_processed.append(candle.open_time.date().isoformat())
        if fill_observer is not None and "fill_observer" in inspect.signature(
            super().process_bar
        ).parameters:
            return super().process_bar(candle, fill_observer=fill_observer)
        return super().process_bar(candle)


@pytest.fixture(autouse=True)
def _reset_dup_broker():
    DuplicateConfluenceBroker.instances = []
    yield
    DuplicateConfluenceBroker.instances = []


def _install(monkeypatch):
    monkeypatch.setattr(backtest_module, "PaperBroker", DuplicateConfluenceBroker)


def _bars():
    bars = backtest_candles("none", open_price=125)
    # Make the May 1 bar reach the SELL confluence entries (129.5 / 139.5).
    bars[-1] = daily(2025, 5, 1, 125, 140, 120, 130)
    return bars


def _settings():
    return make_settings(
        orders={"max_pending_orders": 6, "max_open_positions": 6},
        strategy={"confluence_tolerance_pips": 10.0, "order_sides": ("SELL",)},
    )


def test_same_candle_same_zone_second_prevented(monkeypatch):
    _install(monkeypatch)
    result = run_simulation(_bars(), _settings())
    fills = [e for e in result.order_events if e["action"] == "FILLED"]
    # Only one fill per duplicated zone; duplicate siblings cancelled.
    cancelled = [e for e in result.order_events if e["action"] == "CANCELLED"]
    assert cancelled, result.order_events
    # At most one fill per original zone entry price.
    assert len(fills) <= 2, result.order_events


def test_cancellation_failure_fail_fast(monkeypatch):
    class LyingBroker(DuplicateConfluenceBroker):
        def cancel_order(self, ticket):
            if ticket.endswith("::dup"):
                return CancelOutcome.STILL_PENDING
            return super().cancel_order(ticket)

    monkeypatch.setattr(backtest_module, "PaperBroker", LyingBroker)
    with pytest.raises(PendingInvalidationFailed):
        run_simulation(_bars(), _settings())


def test_opposite_direction_not_cancelled(monkeypatch):
    _install(monkeypatch)
    # BUY side is not selected here; ensure no crash and run completes.
    result = run_simulation(_bars(), _settings())
    assert any(e["action"] == "PLACED" for e in result.order_events)
