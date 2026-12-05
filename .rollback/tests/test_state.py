from __future__ import annotations

import json

import pytest

from helpers import evaluate_candidates, make_settings
from xauusd_bot.orders import PendingOrder, plan_orders
from xauusd_bot.state import BotState, OpenPosition, StateError


def pending(order_id: str = "candidate|BUY") -> PendingOrder:
    return PendingOrder(
        order_id=order_id,
        cycle_id="2025-01/2025-W04",
        candidate_key="STANDALONE_MONTHLY|XAUUSD:MONTHLY:2025-01:L1",
        kind="STANDALONE_MONTHLY",
        side="BUY",
        entry_price=110.5,
        stop_loss=104.5,
        take_profit=116.5,
        lot_size=0.01,
        reference_price=110.0,
        monthly_level_id="XAUUSD:MONTHLY:2025-01:L1",
    )


def test_state_round_trip(tmp_path):
    state = BotState(instrument="XAUUSD")
    state.cycle_id = "2025-01/2025-W04"
    state.monthly_period = "2025-01"
    state.weekly_period = "2025-W04"
    state.candidates = [{"key": "x", "eligible": True}]
    state.add_order(pending())
    state.mark_line_used("XAUUSD:MONTHLY:2025-01:L1", "candidate|BUY", "cycle", "BUY")
    state.credits["BUY"] = 1
    state.broker_orders["candidate|BUY"] = "T1"
    state.open_positions["T1"] = OpenPosition(
        ticket="T1",
        order_id="candidate|BUY",
        candidate_key="STANDALONE_MONTHLY|XAUUSD:MONTHLY:2025-01:L1",
        side="BUY",
        entry_price=110.5,
        stop_loss=104.5,
        take_profit=116.5,
        lot_size=0.01,
        opened_at="2025-02-03 00:00:00",
    )

    path = tmp_path / "state.json"
    state.save(path)

    raw = json.loads(path.read_text(encoding="utf-8"))
    assert raw["version"] == 1
    assert not (tmp_path / "state.json.tmp").exists()

    restored = BotState.load(path, instrument="XAUUSD")
    assert restored.cycle_id == state.cycle_id
    assert restored.pending_orders["candidate|BUY"] == pending()
    assert restored.used_lines == state.used_lines
    assert restored.credits == {"BUY": 1}
    assert restored.open_positions["T1"].ticket == "T1"
    assert restored.broker_orders == {"candidate|BUY": "T1"}
    assert restored.candidates == state.candidates


def test_missing_state_file_starts_empty(tmp_path):
    state = BotState.load(tmp_path / "absent.json", instrument="XAUUSD")
    assert state.pending_orders == {}
    assert state.used_lines == {}
    assert state.cycle_id is None


def test_corrupt_state_raises_instead_of_resetting(tmp_path):
    path = tmp_path / "state.json"
    path.write_text("{not json", encoding="utf-8")
    with pytest.raises(StateError):
        BotState.load(path)


def test_instrument_mismatch_raises(tmp_path):
    path = tmp_path / "state.json"
    BotState(instrument="XAUUSD").save(path)
    with pytest.raises(StateError):
        BotState.load(path, instrument="EURUSD")


def test_used_line_marking_is_idempotent():
    state = BotState()
    state.mark_line_used("line", "order-1", "cycle", "BUY")
    state.mark_line_used("line", "order-2", "cycle", "SELL")
    assert state.used_lines["line"]["order_id"] == "order-1"


def test_restart_does_not_duplicate_orders(tmp_path):
    settings = make_settings(strategy={"order_sides": ("BUY",)})
    _, evaluations = evaluate_candidates(settings)
    first = plan_orders(
        evaluations, settings, "2025-01/2025-W04", market_price=105.0
    )
    assert first.orders

    state = BotState(instrument="XAUUSD", cycle_id="2025-01/2025-W04")
    for order in first.orders:
        state.add_order(order)

    path = tmp_path / "state.json"
    state.save(path)
    restored = BotState.load(path, instrument="XAUUSD")

    existing = restored.pending_order_ids()
    again = plan_orders(
        evaluations,
        settings,
        "2025-01/2025-W04",
        market_price=105.0,
        existing_order_ids=existing,
    )
    assert {order.order_id for order in again.orders}.isdisjoint(existing)
    assert any(reason.value == "DUPLICATE_ORDER" for _, reason in again.skipped)
