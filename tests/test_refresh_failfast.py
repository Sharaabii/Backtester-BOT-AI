"""Permanent coverage for the refresh cancel fail-fast contract.

When a level refresh cannot *prove* that every stale pending order is gone, the
replay must stop before ``broker.process_bar`` is called for the refresh bar and
must never reach a later bar. A stale order must therefore never fill, no
position may be opened from it, no new order may be placed and the previous
cycle's operational state must stay intact.
"""

from __future__ import annotations

import pytest

from helpers import backtest_candles, daily, make_settings
from xauusd_bot.backtest import RefreshCancelFailed, run_simulation
from xauusd_bot.broker import CancelOutcome, PaperBroker

import xauusd_bot.backtest as backtest_module


class FakeBroker(PaperBroker):
    """PaperBroker whose cancel contract can lie, with call accounting.

    ``behaviours`` is a list of ``(fragment, behaviour)`` pairs applied to any
    matching ticket. The supported behaviours model the broker states the
    fail-fast path has to survive.
    """

    instances: list["FakeBroker"] = []
    behaviours: list[tuple[str, str]] = []

    def __init__(self, settings):
        super().__init__(settings)
        FakeBroker.instances.append(self)
        self.bars_processed: list[str] = []
        self.cancel_calls: list[str] = []

    def _behaviour(self, ticket: str) -> str | None:
        for fragment, behaviour in FakeBroker.behaviours:
            if fragment in ticket:
                return behaviour
        return None

    def cancel_order(self, ticket: str) -> CancelOutcome:
        self.cancel_calls.append(ticket)
        behaviour = self._behaviour(ticket)
        if behaviour is None:
            return super().cancel_order(ticket)
        if behaviour == "STILL_PENDING":
            return CancelOutcome.STILL_PENDING          # order left live
        if behaviour == "TERMINAL_BUT_LIVE":
            return CancelOutcome.ALREADY_TERMINAL       # order left live
        if behaviour == "UNKNOWN":
            # The broker has no record of the order and cannot confirm anything.
            self._pending.pop(ticket, None)
            self._known_orders.discard(ticket)
            return CancelOutcome.UNKNOWN
        raise AssertionError(f"unknown behaviour: {behaviour}")

    def process_bar(self, candle):
        self.bars_processed.append(candle.open_time.date().isoformat())
        return super().process_bar(candle)


@pytest.fixture(autouse=True)
def _reset_fake_broker():
    FakeBroker.instances = []
    FakeBroker.behaviours = []
    yield
    FakeBroker.instances = []
    FakeBroker.behaviours = []


def _install(monkeypatch) -> None:
    monkeypatch.setattr(backtest_module, "PaperBroker", FakeBroker)


def _two_pending_bars():
    """The 2025-04 cycle places two BUY limits that both stay pending."""
    bars = backtest_candles("none")
    bars[-1] = daily(2025, 5, 1, 120, 125, 116, 118)
    bars.append(daily(2025, 5, 2, 118, 120, 115, 117))
    return bars


def _two_pending_settings():
    return make_settings(
        orders={"max_pending_orders": 2},
        strategy={"confluence_tolerance_pips": 1.0, "order_sides": ("BUY", "SELL")},
    )


def _position_and_pending_bars():
    """One filled BUY stays open while two other orders remain pending."""
    bars = backtest_candles("none")
    # Fills the 110.5 BUY (low 109) without reaching its 116.5 target or
    # 104.5 stop, and leaves the cycle's other two limits unfilled.
    bars[-1] = daily(2025, 5, 1, 112, 115, 109, 111)
    bars.append(daily(2025, 5, 2, 112, 114, 109, 111))
    return bars


def _position_and_pending_settings():
    return make_settings(
        orders={"max_pending_orders": 3},
        strategy={"confluence_tolerance_pips": 1.0, "order_sides": ("BUY", "SELL")},
    )


def _position_at_refresh_bars():
    """The 2025-05-01 bar fills the 100.5 BUY; it is still open on 2025-06-02."""
    bars = backtest_candles("none")
    bars.append(daily(2025, 6, 2, 105, 106, 104, 105))
    return bars


def _placed(events, prefix: str):
    return [
        event
        for event in events
        if event["action"] == "PLACED" and str(event["time"]).startswith(prefix)
    ]


# -- 1. the refresh bar itself is never executed ------------------------------


def test_cancel_failure_stops_the_refresh_bar(monkeypatch):
    _install(monkeypatch)
    bars = _two_pending_bars()
    # Low 108 reaches the 110.5 limit of the order whose cancel will fail, so an
    # executed bar would fill it immediately.
    bars.append(daily(2025, 6, 2, 112, 114, 108, 111))
    FakeBroker.behaviours = [(":L1|BUY", "STILL_PENDING")]

    with pytest.raises(RefreshCancelFailed) as caught:
        run_simulation(bars, _two_pending_settings())

    failure = caught.value
    broker = FakeBroker.instances[-1]
    assert "2025-06-02" not in broker.bars_processed
    assert broker.bars_processed[-1] == "2025-05-02"

    events = failure.partial.order_events
    assert not [e for e in events if e["action"] in ("FILLED", "CLOSED")]
    assert all(
        not str(e["time"]).startswith("2025-06-02")
        for e in events
        if e["action"] in ("FILLED", "CLOSED")
    )
    assert failure.details["reason"] == "REFRESH_CANCEL_FAILED"
    assert str(failure.details["time"]).startswith("2025-06-02")
    assert failure.details["cycle_id"] == "2025-05/2025-W18"
    assert failure.details["previous_cycle_id"] == "2025-04/2025-W17"

    assert len(failure.details["order_ids"]) == 1
    problem = failure.details["orders"][0]
    assert problem["outcome"] == "STILL_PENDING"
    assert problem["is_pending"] is True
    assert problem["confirmed_gone"] is False
    # The confirmed cancel left both broker and state; the failed one stayed.
    assert [order.order_id for order in broker.pending_orders()] == [
        problem["order_id"]
    ]
    state = failure.details["state"]
    assert state["pending_order_ids"] == [problem["order_id"]]
    assert state["cycle_id"] == "2025-04/2025-W17"


# -- 2. no later bar is processed --------------------------------------------


def test_no_later_bar_is_processed_after_cancel_failure(monkeypatch):
    _install(monkeypatch)
    bars = _two_pending_bars()
    bars.append(daily(2025, 6, 2, 120, 122, 117, 119))   # refresh bar
    bars.append(daily(2025, 6, 3, 112, 114, 100, 105))   # would fill both limits
    bars.append(daily(2025, 6, 4, 105, 106, 100, 101))
    FakeBroker.behaviours = [(":L1|BUY", "STILL_PENDING")]

    with pytest.raises(RefreshCancelFailed) as caught:
        run_simulation(bars, _two_pending_settings())

    broker = FakeBroker.instances[-1]
    assert broker.bars_processed == [
        bar.open_time.date().isoformat() for bar in bars[:-3]
    ]
    assert all(day < "2025-06-02" for day in broker.bars_processed)

    events = caught.value.partial.order_events
    assert not [e for e in events if e["action"] in ("FILLED", "CLOSED")]
    assert _placed(events, "2025-06") == []
    # The stale order is still pending: it never filled on a later bar.
    assert len(broker.pending_orders()) == 1


# -- 3. a partial cancel keeps the real state --------------------------------


def test_partial_cancel_failure_preserves_operational_state(monkeypatch):
    _install(monkeypatch)
    bars = _position_and_pending_bars()
    bars.append(daily(2025, 6, 2, 113, 115, 110, 112))
    FakeBroker.behaviours = [("|SELL", "STILL_PENDING")]

    with pytest.raises(RefreshCancelFailed) as caught:
        run_simulation(bars, _position_and_pending_settings())

    failure = caught.value
    broker = FakeBroker.instances[-1]
    events = failure.partial.order_events

    assert len(_placed(events, "2025-05")) == 3
    confirmed = [
        e
        for e in events
        if e["action"] == "CANCELLED" and e.get("reason") == "CYCLE_REFRESH"
    ]
    assert len(confirmed) == 1
    failed = [e for e in events if e["action"] == "CANCEL_FAILED"]
    assert len(failed) == 1
    failed_id = failed[0]["order_id"]

    # History and audit survive the stop.
    assert any(e["action"] == "FILLED" for e in events)
    assert failure.partial.cycles
    june = [
        c
        for c in failure.partial.cycles
        if str(c["as_of"]).startswith("2025-06-02")
    ]
    assert june and "REFRESH_CANCEL_FAILED" in june[0]["blocked_reasons"]

    state = failure.details["state"]
    # The confirmed cancel is gone from state, the failed one is still tracked.
    assert state["pending_order_ids"] == [failed_id]
    assert confirmed[0]["order_id"] not in state["pending_order_ids"]
    # The cycle, its used lines and the open position were not reset.
    assert state["cycle_id"] == "2025-04/2025-W17"
    assert state["used_lines"]
    assert len(state["open_position_tickets"]) == 1
    assert len(broker.open_positions()) == 1
    assert [order.order_id for order in broker.pending_orders()] == [failed_id]
    # No new cycle was activated and no new order was placed.
    assert _placed(events, "2025-06") == []
    assert not [e for e in events if e.get("reason") == "CYCLE_REFRESH" and e["action"] == "CLOSED"]


# -- 4. an outcome that contradicts the broker --------------------------------


def test_outcome_contradicting_is_pending_fails_fast(monkeypatch):
    _install(monkeypatch)
    bars = _two_pending_bars()
    bars.append(daily(2025, 6, 2, 120, 122, 117, 119))
    FakeBroker.behaviours = [(":L1|BUY", "TERMINAL_BUT_LIVE")]

    with pytest.raises(RefreshCancelFailed) as caught:
        run_simulation(bars, _two_pending_settings())

    failure = caught.value
    events = failure.partial.order_events
    failed = [e for e in events if e["action"] == "CANCEL_FAILED"]
    assert len(failed) == 1
    assert failed[0]["outcome"] == "ALREADY_TERMINAL"
    assert failed[0]["is_pending"] is True
    assert "still pending" in failed[0]["detail"]

    problem = failure.details["orders"][0]
    assert problem["outcome"] == "ALREADY_TERMINAL"
    assert problem["is_pending"] is True
    assert problem["order_id"] in failure.details["order_ids"]
    # The contradictory order is not removed from state as if it were gone.
    assert problem["order_id"] in failure.details["state"]["pending_order_ids"]
    assert "2025-06-02" not in FakeBroker.instances[-1].bars_processed


# -- 5. an unknown cancel outcome --------------------------------------------


def test_unknown_cancel_outcome_fails_fast(monkeypatch):
    _install(monkeypatch)
    bars = _two_pending_bars()
    bars.append(daily(2025, 6, 2, 120, 122, 117, 119))
    FakeBroker.behaviours = [(":L1|BUY", "UNKNOWN")]

    with pytest.raises(RefreshCancelFailed) as caught:
        run_simulation(bars, _two_pending_settings())

    failure = caught.value
    events = failure.partial.order_events
    problem = failure.details["orders"][0]
    assert problem["outcome"] == "UNKNOWN"
    assert problem["is_pending"] is False
    assert problem["confirmed_gone"] is False
    assert problem["order_id"] in failure.details["order_ids"]
    # It is never marked as a confirmed cancellation.
    assert not [
        e
        for e in events
        if e["action"] == "CANCELLED" and e["order_id"] == problem["order_id"]
    ]
    assert problem["order_id"] in failure.details["state"]["pending_order_ids"]
    assert "does not know" in problem["detail"]
    assert "2025-06-02" not in FakeBroker.instances[-1].bars_processed


# -- 6. the ordinary confirmed path is unchanged ------------------------------


def test_confirmed_refresh_still_starts_the_new_cycle(monkeypatch):
    _install(monkeypatch)
    result = run_simulation(
        _position_at_refresh_bars(),
        make_settings(orders={"max_pending_orders": 1}, strategy={"confluence_tolerance_pips": 1.0}),
    )

    closed = [
        e
        for e in result.order_events
        if e["action"] == "CLOSED" and e.get("reason") == "CYCLE_REFRESH"
    ]
    assert closed
    assert _placed(result.order_events, "2025-06-02")
    assert FakeBroker.instances[-1].bars_processed[-1] == "2025-06-02"


# -- 7. process_bar is not called for the failed refresh bar ------------------


def test_process_bar_is_not_called_for_the_failed_refresh_bar(monkeypatch):
    _install(monkeypatch)
    bars = _two_pending_bars()
    bars.append(daily(2025, 6, 2, 112, 114, 108, 111))
    FakeBroker.behaviours = [(":L1|BUY", "STILL_PENDING")]

    with pytest.raises(RefreshCancelFailed):
        run_simulation(bars, _two_pending_settings())

    broker = FakeBroker.instances[-1]
    refresh_date = bars[-1].open_time.date().isoformat()
    assert broker.bars_processed.count(refresh_date) == 0
    assert len(broker.bars_processed) == len(bars) - 1
