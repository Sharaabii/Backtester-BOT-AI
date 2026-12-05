from __future__ import annotations

from datetime import datetime
from pathlib import Path

import pytest

from helpers import backtest_candles, make_settings, near_weekly, standard_monthly
from xauusd_bot.backtest import run_simulation
from xauusd_bot.broker import PaperBroker
from xauusd_bot.market_data import Candle, Timeframe
from xauusd_bot.state import BotState
from xauusd_bot.streaming import MemoryReplayFeed
from xauusd_bot.period_sources import NativePeriodCandleFeed
from xauusd_bot.systems.analysis import TradeAnalysisSystem
from xauusd_bot.systems.contracts import LineBook, NumericLineSnapshot
from xauusd_bot.systems.data import CandleDataSystem
from xauusd_bot.systems.execution import ExecutionSystem
from xauusd_bot.systems.event_ledger import EventLedgerWriter
from xauusd_bot.systems.levels import NumericLineGenerationSystem
from xauusd_bot.systems.trading import TradingSystem

HEADER = (
    "timestamp,bid_open,bid_high,bid_low,bid_close,bid_volume,"
    "ask_open,ask_high,ask_low,ask_close,ask_volume,spread_close"
)


def _write_native(path: Path, rows: list[tuple[str, float, float, float, float]]) -> None:
    with path.open("w", encoding="utf-8", newline="") as handle:
        handle.write(HEADER + "\n")
        for stamp, opening, high, low, close in rows:
            spread = 0.2
            handle.write(
                f"{stamp},{opening},{high},{low},{close},1,"
                f"{opening + spread},{high + spread},{low + spread},{close + spread},1,{spread}\n"
            )


def test_data_system_preserves_open_then_completed_candle_events():
    candles = [Candle(datetime(2025, 1, 1), 100, 105, 95, 102)]
    system = CandleDataSystem(MemoryReplayFeed(candles))
    events = list(system.events())
    assert [type(event).__name__ for event in events] == [
        "BarOpenEvent",
        "CompletedCandleEvent",
    ]
    assert system.total_bars == 1
    assert system.to_dict()["mode"] == "single_pass_replay"


def test_numeric_line_system_publishes_only_numeric_native_line_values(tmp_path):
    monthly = tmp_path / "XAUUSD_1M.csv"
    weekly = tmp_path / "XAUUSD_1W.csv"
    _write_native(monthly, [("2025-01-01 00:00:00", 100, 180, 100, 150)])
    _write_native(weekly, [("2024-12-30 00:00:00", 100, 180, 100, 150)])

    native_data = NativePeriodCandleFeed(monthly, weekly)
    candle_data = CandleDataSystem(MemoryReplayFeed([]), native_data)
    line_system = NumericLineGenerationSystem(
        "XAUUSD", source_metadata=native_data.metadata
    )

    # Weekly is released after its own close; Monthly remains unavailable
    # until the calendar month has closed.
    weekly_event = candle_data.advance_native_periods(datetime(2025, 1, 31, 23, 59))
    assert len(weekly_event) == 1
    assert weekly_event[0].timeframe is Timeframe.WEEKLY
    line_system.consume(weekly_event)
    assert line_system.line_book().monthly is None
    assert line_system.line_book().weekly is not None

    monthly_event = candle_data.advance_native_periods(datetime(2025, 2, 1, 0, 0))
    assert len(monthly_event) == 1
    assert monthly_event[0].timeframe is Timeframe.MONTHLY
    line_system.consume(monthly_event)
    book = line_system.line_book()

    assert book.monthly is not None and book.weekly is not None
    assert len(book.monthly.lines) == len(book.weekly.lines) == 9
    assert [line.price for line in book.monthly.lines] == pytest.approx(
        [100, 110, 120, 130, 140, 150, 160, 170, 180]
    )
    serialized = book.to_dict()
    assert serialized["monthly"]["lines"][0]["price"] == pytest.approx(100)
    assert "image" not in str(serialized).lower()
    assert "chart" not in serialized
    # A poisoned execution candle cannot mutate native line prices.
    original_prices = [line.price for line in book.monthly.lines]
    line_system.add(Candle(datetime(2025, 2, 1), 100, 9999, 1, 5000))
    assert [line.price for line in line_system.line_book().monthly.lines] == original_prices
    assert line_system.to_dict()["execution_candles_used_for_levels"] == 0
    assert line_system.to_dict()["images_emitted"] is False


def test_trading_system_consumes_numeric_line_book_and_emits_order_intents():
    settings = make_settings(strategy={"confluence_tolerance_pips": 5.0})
    monthly_levels = standard_monthly()
    weekly_levels = near_weekly()
    monthly_snapshot = NumericLineSnapshot.from_level_set(
        monthly_levels,
        available_at=datetime(2025, 2, 1),
        source_sha256="a" * 64,
    )
    weekly_snapshot = NumericLineSnapshot.from_level_set(
        weekly_levels,
        available_at=datetime(2025, 1, 27),
        source_sha256="b" * 64,
    )
    book = LineBook(monthly_snapshot, weekly_snapshot, monthly_levels, weekly_levels)

    trader = TradingSystem(settings)
    decision = trader.evaluate(
        book,
        datetime(2025, 2, 3),
        BotState(instrument="XAUUSD"),
        market_price=105.0,
    )

    assert decision.monthly_snapshot_id == monthly_snapshot.snapshot_id
    assert decision.weekly_snapshot_id == weekly_snapshot.snapshot_id
    assert decision.order_intents
    serialized = decision.to_dict()
    assert serialized["line_snapshots_used"]["monthly"] == monthly_snapshot.snapshot_id
    assert serialized["order_intents"]
    assert not hasattr(trader, "broker")
    assert not hasattr(trader, "data_feed")


def test_execution_system_wraps_broker_without_exposing_it_to_strategy():
    settings = make_settings()
    execution = ExecutionSystem.simulation(settings)
    assert execution.adapter_name == "PaperBroker"
    assert isinstance(execution.adapter, PaperBroker)
    assert execution.pending_orders() == ()
    assert execution.size() == 0


def test_trade_analysis_is_post_execution_read_only_and_reconciles_trade_groups():
    settings = make_settings()
    backtest = run_simulation(backtest_candles("tp"), settings)
    analyzer = TradeAnalysisSystem("Asia/Tehran")
    report = analyzer.analyze(backtest.trades, backtest.order_events).to_dict()

    assert report["trade_count"] == 1
    assert report["overall"]["net_pnl"] == pytest.approx(6.0)
    assert report["by_side"]["BUY"]["trades"] == 1
    assert report["by_setup_kind"]
    assert report["by_exit_reason"]["TAKE_PROFIT"]["wins"] == 1
    assert report["strategy_feedback_enabled"] is False
    assert report["execution_flow"]["placed"] >= 1
    assert backtest.trade_analysis["trade_count"] == 1


def test_native_modular_pipeline_records_numeric_line_snapshot_ids(tmp_path):
    from dataclasses import replace

    from datetime import timedelta

    from xauusd_bot.config import DataSettings

    monthly = tmp_path / "XAUUSD_1M.csv"
    weekly = tmp_path / "XAUUSD_1W.csv"
    _write_native(
        monthly,
        [
            ("2024-01-01 00:00:00", 100, 180, 90, 150),
            ("2024-02-01 00:00:00", 150, 190, 110, 160),
        ],
    )
    weekly_rows = []
    for week_index in range(9):
        day = datetime(2024, 1, 1) + timedelta(days=7 * week_index)
        weekly_rows.append(
            (day.strftime("%Y-%m-%d 00:00:00"), 120, 180 + week_index, 100, 140)
        )
    _write_native(weekly, weekly_rows)

    base = make_settings()
    settings = replace(
        base,
        data=DataSettings(
            base_csv="unused-execution.csv",
            base_timeframe="M15",
            monthly_levels_csv=str(monthly),
            weekly_levels_csv=str(weekly),
            legacy_period_aggregation_enabled=False,
            display_timezone="Asia/Tehran",
        ),
    )
    execution_candles = [
        Candle(datetime(2024, 3, 4, 0, 0), 150, 152, 149, 151),
        Candle(datetime(2024, 3, 4, 0, 15), 151, 153, 150, 152),
    ]

    result = run_simulation(execution_candles, settings)

    assert result.cycles
    cycle = result.cycles[0]
    assert cycle["monthly"]["period"] == "2024-02"
    assert cycle["weekly"]["period"] == "2024-W09"
    assert cycle["line_snapshots_used"]["monthly"].startswith("XAUUSD:MONTHLY:2024-02:")
    assert cycle["line_snapshots_used"]["weekly"].startswith("XAUUSD:WEEKLY:2024-W09:")
    assert result.data_sources["systems"]["architecture"] == "modular_monolith"
    assert result.data_sources["systems"]["levels"]["system"] == "numeric_line_generation"
    assert result.metrics["replay"]["periods"]["execution_candles_used_for_levels"] == 0
    assert result.data_sources["systems"]["data"]["native_period_sources"]["source_mode"] == "native_timeframe_candle_files"
    assert result.data_sources["systems"]["data"]["native_periods_published"] == {
        "MONTHLY": 2,
        "WEEKLY": 9,
    }
    assert result.data_sources["systems"]["levels"]["system"] == "numeric_line_generation"
    assert result.trade_analysis["strategy_feedback_enabled"] is False
    assert result.to_dict()["trade_analysis"]["trade_count"] == 0


def test_event_ledger_observes_full_trade_chain_without_changing_backtest_result(tmp_path):
    import json
    from dataclasses import replace

    from xauusd_bot.config import DataSettings

    monthly = tmp_path / "XAUUSD_1M.csv"
    weekly = tmp_path / "XAUUSD_1W.csv"
    _write_native(monthly, [("2025-04-01 00:00:00", 150, 180, 100, 140)])
    _write_native(weekly, [("2025-04-21 00:00:00", 140, 180, 100, 145)])

    base = make_settings(
        strategy={"confluence_tolerance_pips": 5.0},
        orders={"max_pending_orders": 1},
        execution={"eod_close_enabled": False},
    )
    settings = replace(
        base,
        data=DataSettings(
            base_csv="unused-execution.csv",
            base_timeframe="M15",
            monthly_levels_csv=str(monthly),
            weekly_levels_csv=str(weekly),
            legacy_period_aggregation_enabled=False,
            display_timezone="Asia/Tehran",
        ),
    )

    # The same immutable candle inputs and settings are replayed twice. The
    # observational ledger must not change trades, equity, metrics or audits.
    candles_without_ledger = backtest_candles("tp")
    candles_with_ledger = backtest_candles("tp")
    baseline = run_simulation(candles_without_ledger, settings)

    ledger_path = tmp_path / "events.jsonl"
    ledger = EventLedgerWriter(ledger_path, run_id="phase1-run", instrument="XAUUSD")
    ledger.emit("RUN_QUEUED", source_system="runner")
    ledger.emit("RUN_STARTED", source_system="runner")
    observed = run_simulation(candles_with_ledger, settings, event_sink=ledger)
    ledger.finish("COMPLETED", payload={"trades": len(observed.trades)})

    assert observed.to_dict() == baseline.to_dict()
    assert len(observed.trades) == 1

    records = [json.loads(line) for line in ledger_path.read_text(encoding="utf-8").splitlines()]
    assert [record["sequence"] for record in records] == list(range(1, len(records) + 1))
    assert records[-1]["event_type"] == "RUN_COMPLETED"
    assert all(record["run_id"] == "phase1-run" for record in records)

    def first(event_type):
        return next(record for record in records if record["event_type"] == event_type)

    decision = first("STRATEGY_DECISION_CREATED")
    candidate = first("CANDIDATE_EVALUATED")
    intent = first("ORDER_INTENT_CREATED")
    placed = first("ORDER_PLACED")
    filled = first("ORDER_FILLED")
    closed = first("TRADE_CLOSED")

    assert decision["candle_id"].startswith("XAUUSD|M15|")
    assert candidate["decision_id"] == decision["decision_id"]
    assert candidate["candidate_id"]
    assert candidate["line_ids"]
    assert candidate["line_snapshot_ids"]["monthly"]
    assert candidate["line_snapshot_ids"]["weekly"]
    assert intent["candidate_id"] == candidate["candidate_id"]
    assert intent["decision_id"] == decision["decision_id"]
    assert intent["order_id"] == placed["order_id"]
    assert placed["candidate_id"] == candidate["candidate_id"]
    assert placed["decision_id"] == decision["decision_id"]
    assert filled["order_id"] == placed["order_id"]
    assert filled["candidate_id"] == candidate["candidate_id"]
    assert filled["decision_id"] == decision["decision_id"]
    assert filled["fill_id"]
    assert filled["line_ids"] == candidate["line_ids"]
    assert filled["trade_id"] == closed["trade_id"]
    assert closed["order_id"] == placed["order_id"]
    assert closed["candidate_id"] == candidate["candidate_id"]
    assert closed["decision_id"] == decision["decision_id"]
    assert closed["fill_id"] == filled["fill_id"]
    assert closed["line_ids"] == candidate["line_ids"]
    assert closed["candle_id"].startswith("XAUUSD|M15|")

    native_publishes = [
        record for record in records if record["event_type"] == "NATIVE_PERIOD_CANDLE_PUBLISHED"
    ]
    line_publishes = [
        record for record in records if record["event_type"] == "NUMERIC_LINE_SNAPSHOT_PUBLISHED"
    ]
    assert {record["payload"]["timeframe"] for record in native_publishes} == {"MONTHLY", "WEEKLY"}
    assert len(line_publishes) == 2
    assert all(len(record["payload"]["lines"]) == 9 for record in line_publishes)
