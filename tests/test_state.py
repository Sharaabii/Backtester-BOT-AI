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
    assert raw["version"] == 2
    assert not (tmp_path / "state.json.tmp").exists()

    restored = BotState.load(path, instrument="XAUUSD")
    assert restored.cycle_id == state.cycle_id
    assert restored.pending_orders["candidate|BUY"] == pending()
    assert restored.used_lines == state.used_lines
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


def test_used_line_marking_is_idempotent_per_side():
    state = BotState()
    state.mark_line_used("line", "order-1", "cycle", "BUY")
    # Same side is idempotent: the first consumer wins.
    state.mark_line_used("line", "order-2", "cycle", "BUY")
    assert state.is_line_used("line", "BUY")
    assert state.used_lines["line|BUY"]["order_id"] == "order-1"
    # A different side is an independent credit.
    state.mark_line_used("line", "order-3", "cycle", "SELL")
    assert state.is_line_used("line", "SELL")
    assert state.used_lines["line|SELL"]["order_id"] == "order-3"
    assert "line|BUY" in state.used_line_ids()
    assert "line|SELL" in state.used_line_ids()


def test_restart_does_not_duplicate_orders(tmp_path):
    settings = make_settings(strategy={"order_sides": ("BUY",)})
    _, evaluations = evaluate_candidates(settings, market_price=105.0)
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


# -- permanent State v1 -> v2 migration coverage -------------------------------


LINE = "XAUUSD:MONTHLY:2025-01:L0"


def _payload(version, used_lines, **extra):
    payload = {
        "version": version,
        "instrument": "XAUUSD",
        "cycle_id": "2025-01/2025-W04",
        "used_lines": used_lines,
    }
    payload.update(extra)
    return payload


def test_v1_bare_with_side_migrates_to_that_side_only():
    state = BotState.from_dict(
        _payload(1, {LINE: {"line_id": LINE, "side": "BUY", "order_id": "o1"}})
    )
    assert set(state.used_lines) == {f"{LINE}|BUY"}
    assert state.is_line_used(LINE, "BUY")
    assert not state.is_line_used(LINE, "SELL")


def test_v1_bare_without_side_migrates_to_both_sides():
    state = BotState.from_dict(_payload(1, {LINE: {"line_id": LINE, "order_id": "o1"}}))
    assert set(state.used_lines) == {f"{LINE}|BUY", f"{LINE}|SELL"}
    assert state.is_line_used(LINE, "BUY")
    assert state.is_line_used(LINE, "SELL")


def test_v2_composite_buy_is_preserved_exactly():
    entry = {"line_id": LINE, "side": "BUY", "order_id": "o1", "cycle_id": "c"}
    state = BotState.from_dict(_payload(2, {f"{LINE}|BUY": entry}))
    assert state.used_lines == {f"{LINE}|BUY": entry}


def test_v2_composite_sell_is_preserved_exactly():
    entry = {"line_id": LINE, "side": "SELL", "order_id": "o2", "cycle_id": "c"}
    state = BotState.from_dict(_payload(2, {f"{LINE}|SELL": entry}))
    assert state.used_lines == {f"{LINE}|SELL": entry}


def test_v2_both_sides_are_independent():
    buy = {"line_id": LINE, "side": "BUY", "order_id": "o1"}
    sell = {"line_id": LINE, "side": "SELL", "order_id": "o2"}
    state = BotState.from_dict(_payload(2, {f"{LINE}|BUY": buy, f"{LINE}|SELL": sell}))
    assert state.used_lines[f"{LINE}|BUY"]["order_id"] == "o1"
    assert state.used_lines[f"{LINE}|SELL"]["order_id"] == "o2"


def test_v3_is_rejected():
    with pytest.raises(StateError, match="unsupported state version"):
        BotState.from_dict(_payload(3, {}))


def test_bare_and_composite_conflict_raises():
    payload = _payload(
        2,
        {
            LINE: {"line_id": LINE, "order_id": "bare"},
            f"{LINE}|BUY": {"line_id": LINE, "side": "BUY", "order_id": "explicit"},
        },
    )
    with pytest.raises(StateError, match="conflicting used_lines migration"):
        BotState.from_dict(payload)


def test_migrated_state_saves_and_reloads(tmp_path):
    payload = _payload(1, {LINE: {"line_id": LINE, "order_id": "o1"}})
    path = tmp_path / "state.json"
    path.write_text(json.dumps(payload), encoding="utf-8")

    migrated = BotState.load(path, instrument="XAUUSD")
    migrated.save(path)
    reloaded = BotState.load(path, instrument="XAUUSD")

    assert reloaded.used_lines == migrated.used_lines
    assert set(reloaded.used_lines) == {f"{LINE}|BUY", f"{LINE}|SELL"}


def test_migration_preserves_cycle_id_and_order_ids(tmp_path):
    order = pending("old|BUY").to_dict()
    payload = _payload(
        1,
        {LINE: {"line_id": LINE, "order_id": "o1"}},
        pending_orders=[order],
    )
    path = tmp_path / "state.json"
    path.write_text(json.dumps(payload), encoding="utf-8")

    state = BotState.load(path, instrument="XAUUSD")
    assert state.cycle_id == "2025-01/2025-W04"
    assert state.pending_orders["old|BUY"].order_id == "old|BUY"
    assert state.pending_orders["old|BUY"].cycle_id == "2025-01/2025-W04"


def test_migration_is_idempotent():
    payload = _payload(1, {LINE: {"line_id": LINE, "order_id": "o1"}})
    first = BotState.from_dict(payload)
    second = BotState.from_dict(payload)
    assert first.used_lines == second.used_lines

    round_trip = BotState.from_dict(first.to_dict())
    assert round_trip.used_lines == first.used_lines


def test_empty_state_payload_is_empty():
    state = BotState.from_dict(_payload(1, {}))
    assert state.used_lines == {}
    assert state.pending_orders == {}
    assert state.open_positions == {}
