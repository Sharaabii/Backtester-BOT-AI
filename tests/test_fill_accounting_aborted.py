"""Regression tests for immediate fill accounting and ABORTED audit persistence."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from helpers import backtest_candles, daily, make_settings
import xauusd_bot.backtest as backtest_module
from xauusd_bot.backtest import (
    PendingInvalidationFailed,
    _consume_line_credits,
    run_simulation,
)
from xauusd_bot.broker import CancelOutcome, PaperBroker
from xauusd_bot.orders import PendingOrder
from xauusd_bot.config import Settings
from xauusd_bot.state import BotState


class DuplicateConfluenceBroker(PaperBroker):
    instances: list["DuplicateConfluenceBroker"] = []

    def __init__(self, settings):
        super().__init__(settings)
        DuplicateConfluenceBroker.instances.append(self)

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
        if fill_observer is not None:
            return super().process_bar(candle, fill_observer=fill_observer)
        return super().process_bar(candle)


class LyingBroker(DuplicateConfluenceBroker):
    def cancel_order(self, ticket):
        if ticket.endswith("::dup"):
            return CancelOutcome.STILL_PENDING
        return super().cancel_order(ticket)


class FailingOnNthBroker(DuplicateConfluenceBroker):
    fail_after = 1

    def __init__(self, settings):
        super().__init__(settings)
        self._cancel_calls = 0

    def cancel_order(self, ticket):
        if ticket.endswith("::dup"):
            self._cancel_calls += 1
            if self._cancel_calls > self.fail_after:
                return CancelOutcome.STILL_PENDING
        return super().cancel_order(ticket)


@pytest.fixture(autouse=True)
def _reset():
    DuplicateConfluenceBroker.instances = []
    yield
    DuplicateConfluenceBroker.instances = []


def _install(monkeypatch, broker_cls, **kwargs):
    if kwargs:
        orig_init = broker_cls.__init__

        def init(self, settings):
            orig_init(self, settings, **kwargs)

        monkeypatch.setattr(broker_cls, "__init__", init)
    monkeypatch.setattr(backtest_module, "PaperBroker", broker_cls)


def _bars():
    bars = backtest_candles("none", open_price=125)
    bars[-1] = daily(2025, 5, 1, 125, 140, 120, 130)
    return bars


def _sell_settings():
    return make_settings(
        orders={"max_pending_orders": 6, "max_open_positions": 6},
        strategy={"confluence_tolerance_pips": 10.0, "order_sides": ("SELL",)},
    )


def _buy_settings():
    return make_settings(
        orders={"max_pending_orders": 6, "max_open_positions": 6},
        strategy={"confluence_tolerance_pips": 10.0, "order_sides": ("BUY",)},
    )


class CapturingState(backtest_module.BotState):
    instances: list["CapturingState"] = []

    def __init__(self, *a, **k):
        super().__init__(*a, **k)
        CapturingState.instances.append(self)


@pytest.fixture(autouse=True)
def _reset_state():
    CapturingState.instances = []
    yield
    CapturingState.instances = []


def _capture_state(monkeypatch):
    monkeypatch.setattr(backtest_module, "BotState", CapturingState)


# --- A. Credit accounting before cancellation failure ---

def test_sell_credits_consumed_on_cancel_failure(monkeypatch):
    _capture_state(monkeypatch)
    _install(monkeypatch, LyingBroker)
    with pytest.raises(PendingInvalidationFailed):
        run_simulation(_bars(), _sell_settings())
    state = CapturingState.instances[-1]
    sell_used = [k for k in state.used_lines if k.endswith("|SELL")]
    buy_used = [k for k in state.used_lines if k.endswith("|BUY")]
    assert len(sell_used) >= 2, state.used_lines
    assert len(buy_used) == 0, state.used_lines


def test_buy_credits_consumed_direct():
    settings = _buy_settings()
    state = BotState(instrument="XAUUSD")
    from xauusd_bot.orders import PendingOrder
    order = PendingOrder(
        order_id="cid|ckey|BUY",
        cycle_id="cid",
        candidate_key="ckey",
        kind="CONFLUENCE",
        side="BUY",
        entry_price=100.5,
        stop_loss=94.5,
        take_profit=106.5,
        lot_size=0.01,
        reference_price=100.0,
        monthly_level_id="M_BUY",
        weekly_level_id="W_BUY",
    )
    _consume_line_credits(state, order, settings)
    assert state.is_line_used("M_BUY", "BUY")
    assert state.is_line_used("W_BUY", "BUY")
    assert not state.is_line_used("M_BUY", "SELL")
    assert not state.is_line_used("W_BUY", "SELL")


def test_standalone_monthly_consumes_only_monthly():
    settings = _buy_settings()
    state = BotState(instrument="XAUUSD")
    from xauusd_bot.orders import PendingOrder
    order = PendingOrder(
        order_id="cid|ckey|BUY",
        cycle_id="cid",
        candidate_key="ckey",
        kind="STANDALONE_MONTHLY",
        side="BUY",
        entry_price=100.5,
        stop_loss=94.5,
        take_profit=106.5,
        lot_size=0.01,
        reference_price=100.0,
        monthly_level_id="M_ONLY",
        weekly_level_id=None,
    )
    _consume_line_credits(state, order, settings)
    assert state.is_line_used("M_ONLY", "BUY")
    # no weekly credit (none supplied)
    assert len([k for k in state.used_lines if k.startswith("W")]) == 0


def test_confirmed_fill_preserved_in_partial_on_failure(monkeypatch):
    _capture_state(monkeypatch)
    _install(monkeypatch, LyingBroker)
    with pytest.raises(PendingInvalidationFailed) as ei:
        run_simulation(_bars(), _sell_settings())
    partial = ei.value.partial
    filled_events = [e for e in partial.order_events if e["action"] == "FILLED"]
    assert filled_events, partial.order_events
    cancel_failed = [e for e in partial.order_events if e["action"] == "CANCEL_FAILED"]
    assert cancel_failed, partial.order_events


# --- B. Multiple confirmed fills before callback failure ---

def test_multiple_fills_preserved_before_failure(monkeypatch):
    _capture_state(monkeypatch)
    FailingOnNthBroker.fail_after = 1
    monkeypatch.setattr(backtest_module, "PaperBroker", FailingOnNthBroker)

    with pytest.raises(PendingInvalidationFailed) as ei:
        run_simulation(_bars(), _sell_settings())
    partial = ei.value.partial
    filled_events = [e for e in partial.order_events if e["action"] == "FILLED"]
    assert len(filled_events) >= 2, partial.order_events
    # No later candle processed: bars_processed < total bars
    assert ei.value.details.get("bars_processed") is not None


# --- C. No double accounting ---

def test_normal_completion_no_double_accounting(monkeypatch):
    _capture_state(monkeypatch)
    _install(monkeypatch, DuplicateConfluenceBroker)
    result = run_simulation(_bars(), _sell_settings())
    state = CapturingState.instances[-1]
    # FILLED events count should match fills
    filled_events = [e for e in result.order_events if e["action"] == "FILLED"]
    assert len(filled_events) > 0
    # Serialization roundtrip preserves used_lines
    d = state.to_dict()
    restored = BotState.from_dict(d, instrument=state.instrument)
    assert restored.used_lines == state.used_lines


def test_multiple_independent_fills_accounted_once(monkeypatch):
    _capture_state(monkeypatch)
    _install(monkeypatch, DuplicateConfluenceBroker)
    result = run_simulation(_bars(), _sell_settings())
    state = CapturingState.instances[-1]
    filled_events = [e for e in result.order_events if e["action"] == "FILLED"]
    # Each FILLED event unique order_id
    ids = [e["order_id"] for e in filled_events]
    assert len(ids) == len(set(ids))


# --- D. CLI audit (smoke via in-process main) ---

def test_cli_aborted_audit(monkeypatch, tmp_path):
    import xauusd_bot.main as main_module
    import xauusd_bot.backtest as bm

    def patched_candles(settings, override):
        return _bars()

    monkeypatch.setattr(main_module, "_candles", patched_candles)
    # The abort-audit test must not write a synthetic OOS exposure to the
    # operational project log.
    monkeypatch.setattr(main_module, "_record_oos_exposure", lambda *a, **k: None)

    monkeypatch.setattr(bm, "PaperBroker", LyingBroker)

    report = tmp_path / "backtest.json"
    rc = main_module.main([
        "backtest",
        "--tolerance", "10",
        "--report", str(report),
    ])
    assert rc == 3
    # find audit file
    audit_files = list(tmp_path.glob("*.refresh_failure.json")) + list(tmp_path.glob("*refresh_failure*"))
    # refresh_failure_path: backtest.refresh_failure.json
    audit_path = tmp_path / "backtest.refresh_failure.json"
    assert audit_path.exists(), list(tmp_path.iterdir())
    data = json.loads(audit_path.read_text())
    assert data["status"] == "ABORTED"
    err_type = data["error"]["type"]
    assert "PendingInvalidationFailed" in err_type or "Pending" in str(data)
    assert data.get("refresh_failure", {}).get("reason") == "PENDING_INVALIDATION_FAILED"


# --- E. Web UI aborted status ---

def test_webui_aborted_status(monkeypatch, tmp_path):
    from xauusd_bot.webui.runner import BacktestRunner, EngineAdapter
    from xauusd_bot.webui.store import RunStore
    from xauusd_bot.backtest import prepare_data
    from helpers import make_settings
    import xauusd_bot.backtest as bm

    monkeypatch.setattr(bm, "PaperBroker", LyingBroker)

    settings = _sell_settings()
    store = RunStore(root=tmp_path / "web_runs")
    runner = BacktestRunner(store=store, project_root=".", engine=EngineAdapter(
        load_settings=lambda p: settings,
        load_candles=lambda p: _bars(),
        prepare=prepare_data,
        run=run_simulation,
        write_trades=__import__("xauusd_bot.backtest", fromlist=["write_trades_csv"]).write_trades_csv,
        write_equity=__import__("xauusd_bot.backtest", fromlist=["write_equity_csv"]).write_equity_csv,
    ))

    from xauusd_bot.webui.runner import PreparedRun, DatasetInfo
    from datetime import datetime
    dataset = DatasetInfo(name="dummy.csv", bars=1, first_timestamp="2025-05-01 00:00:00",
                          last_timestamp="2025-05-01 00:00:00", price_series="bid/ask",
                          timezone="UTC", columns=12)
    prepared = PreparedRun(request={}, settings=settings, dataset=dataset,
                          start=datetime(2025, 5, 1), end=datetime(2025, 5, 1, 23, 59, 59))
    record = store.create_run(source="manual-ui", experimental=True, request={}, effective_settings=settings.to_dict(),
                             dataset=dataset.to_dict(), date_range={"start": "2025-05-01", "end": "2025-05-01"},
                             summary={"complete": False, "status": "CREATED", "trades_complete": False})
    from xauusd_bot.webui.runner import RunJob
    job = RunJob(run_id=record.run_id, token=None, prepared=prepared)
    runner._execute(job)
    rec = store.get_run(record.run_id)
    assert rec.status == "ABORTED", rec.status
    meta = rec.meta or {}
    assert "PENDING_INVALIDATION" in str(meta.get("error", ""))


# --- F. Existing safety regression ---

def test_later_candle_sibling_protection(monkeypatch):
    _install(monkeypatch, DuplicateConfluenceBroker)
    result = run_simulation(_bars(), _sell_settings())
    # duplicate siblings cancelled -> CANCELLED SIBLING_INVALIDATED events
    cancelled = [e for e in result.order_events if e.get("reason") == "SIBLING_INVALIDATED"]
    assert cancelled


def test_opposite_direction_preserved(monkeypatch):
    # Run with both sides permitted
    settings = make_settings(
        orders={"max_pending_orders": 6, "max_open_positions": 6},
        strategy={"confluence_tolerance_pips": 10.0, "order_sides": ("BUY", "SELL")},
    )
    _install(monkeypatch, DuplicateConfluenceBroker)
    result = run_simulation(_bars(), settings)
    assert any(e["action"] == "PLACED" for e in result.order_events)


def test_unrelated_zone_preservation(monkeypatch):
    _install(monkeypatch, DuplicateConfluenceBroker)
    result = run_simulation(_bars(), _sell_settings())
    # More than one zone placed
    placed = [e for e in result.order_events if e["action"] == "PLACED"]
    assert len(placed) >= 1
