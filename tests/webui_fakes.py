"""Shared fixtures for the Web UI tests.

Everything here is synthetic: a temporary project directory with a small Bid/Ask
CSV and a YAML configuration, plus an injectable engine adapter.  No test ever
touches the real dataset, ``config/default.yaml``, ``reports/`` or ``state/``.
"""

from __future__ import annotations

import json
import threading
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from xauusd_bot.config import load_settings
from xauusd_bot.webui.runner import EngineAdapter

DATASET_NAME = "TEST_15m.csv"
SINGLE_PRICE_NAME = "LEGACY_M5.csv"

PROJECT_CONFIG = """\
instrument: XAUUSD
price_decimals: 2

data:
  base_csv: TEST_15m.csv
  base_timeframe: M15
  legacy_period_aggregation_enabled: true

account:
  initial_balance: 10000.0
  contract_size: 100.0

orders:
  lot_size: 0.01
  buy_offset_price: 0.50
  sell_offset_price: 0.50
  stop_loss_pips: 60.0
  take_profit_pips: 60.0
  max_pending_orders: 4
  max_open_positions: 2

strategy:
  confluence_tolerance_pips:
  confluence_entry_reference:
  line_credit_ownership:
  order_sides:
  refresh_position_policy: close_all

execution:
  mode: simulation
  live_trading_enabled: false
  eod_close_enabled: false

costs:
  spread_price: 0.30

backtest:
  development_start: "2024-01-01"
  development_end: "2024-03-31"
  validation_start: "2024-04-01"
  validation_end: "2024-06-30"
  out_of_sample_start: "2024-07-01"
  out_of_sample_end: "2024-12-31"
"""


def write_bidask_csv(path: Path, days: int = 366, start: datetime | None = None) -> Path:
    """A valid 12-column Bid/Ask feed (the only format the UI offers)."""
    moment = start or datetime(2024, 1, 1)
    lines = [
        "timestamp,bid_open,bid_high,bid_low,bid_close,bid_volume,"
        "ask_open,ask_high,ask_low,ask_close,ask_volume,spread_close"
    ]
    for index in range(days):
        stamp = (moment + timedelta(days=index)).strftime("%Y-%m-%d %H:%M:%S+00:00")
        bid = 2000.0 + index * 0.5
        lines.append(
            f"{stamp},{bid},{bid + 2.0},{bid - 2.0},{bid + 1.0},1.0,"
            f"{bid + 0.3},{bid + 2.3},{bid - 1.7},{bid + 1.3},1.0,0.3"
        )
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def write_single_price_csv(path: Path, days: int = 30) -> Path:
    """A legacy 6-column OHLCV feed, which the UI must not offer."""
    lines = ["time,open,high,low,close,volume"]
    for index in range(days):
        stamp = (datetime(2024, 1, 1) + timedelta(days=index)).strftime("%Y.%m.%d %H:%M")
        lines.append(f"{stamp},2000,2010,1990,2005,10")
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


@dataclass
class FakeProject:
    root: Path
    config_path: Path
    dataset_path: Path

    @property
    def runs_root(self) -> Path:
        return self.root / "web_runs"


def make_project(tmp_path: Path) -> FakeProject:
    root = tmp_path / "project"
    (root / "config").mkdir(parents=True)
    config_path = root / "config" / "default.yaml"
    config_path.write_text(PROJECT_CONFIG, encoding="utf-8")
    dataset_path = write_bidask_csv(root / DATASET_NAME)
    return FakeProject(root=root, config_path=config_path, dataset_path=dataset_path)


# ---------------------------------------------------------------------------
# Engine doubles
# ---------------------------------------------------------------------------


class FakeTrade:
    """Minimal closed trade: only what the store and the counts need."""

    def __init__(self, side: str, net_pnl: float = 1.25, index: int = 1) -> None:
        self.side = side
        self.net_pnl = net_pnl
        self.index = index
        self.order_id = f"order-{index}"
        self.ticket = f"ticket-{index}"
        self.kind = "CONFLUENCE"
        self.candidate_key = f"candidate-{index}"
        self.lot_size = 0.01
        self.entry_price = 2000.3 if side == "BUY" else 2000.0
        self.stop_loss = 1994.3
        self.take_profit = 2006.3
        self.entry_time = datetime(2024, 1, 2, 0, 0)
        self.exit_time = datetime(2024, 1, 3, 0, 0)
        self.exit_price = 2006.0 if side == "BUY" else 1994.0
        self.exit_reason = "TAKE_PROFIT" if side == "BUY" else "STOP_LOSS"
        self.gross_pnl = 1.5 if side == "BUY" else -1.5
        self.costs = 0.25
        self.spread_cost = 0.25
        self.commission = 0.0
        self.slippage_cost = 0.0
        self.swap_cost = 0.0
        self.ambiguous = False
        self.reference_price = 2000.0
        self.cycle_id = "2024-01/2024-W01"
        self.monthly_level_id = "M1"
        self.weekly_level_id = "W1"
        self.entry_candle_exit = False

    @property
    def duration_seconds(self) -> float:
        return (self.exit_time - self.entry_time).total_seconds()

    def to_dict(self) -> dict[str, Any]:
        return {
            "order_id": self.order_id,
            "ticket": self.ticket,
            "kind": self.kind,
            "candidate_key": self.candidate_key,
            "cycle_id": self.cycle_id,
            "side": self.side,
            "lot_size": self.lot_size,
            "reference_price": self.reference_price,
            "entry_time": self.entry_time.isoformat(sep=" "),
            "exit_time": self.exit_time.isoformat(sep=" "),
            "entry_price": self.entry_price,
            "exit_price": self.exit_price,
            "stop_loss": self.stop_loss,
            "take_profit": self.take_profit,
            "gross_pnl": self.gross_pnl,
            "spread_cost": self.spread_cost,
            "commission": self.commission,
            "slippage_cost": self.slippage_cost,
            "swap_cost": self.swap_cost,
            "costs": self.costs,
            "net_pnl": self.net_pnl,
            "exit_reason": self.exit_reason,
            "ambiguous": self.ambiguous,
            "duration_seconds": self.duration_seconds,
            "monthly_level_id": self.monthly_level_id,
            "weekly_level_id": self.weekly_level_id,
            "entry_candle_exit": self.entry_candle_exit,
        }


class FakeResult:
    """Stands in for ``BacktestResult`` with the attributes the UI reads."""

    def __init__(self, *, buy: int = 2, sell: int = 1, warnings: tuple[str, ...] | None = None) -> None:
        self.trades = [FakeTrade("BUY", index=i + 1) for i in range(buy)] + [
            FakeTrade("SELL", index=100 + i) for i in range(sell)
        ]
        self.bars = 90
        self.cycles = [{"cycle_id": "2024-01/2024-W01"}] * 3
        self.evaluations = [{"eligible": True}] * 5
        self.order_events = [{"action": "PLACED"}] * 4
        self.equity_curve = [
            {"time": "2024-01-01 00:00:00", "balance": 10000.0, "equity": 10000.0, "open_positions": 0},
            {"time": "2024-01-03 00:00:00", "balance": 10003.75, "equity": 10003.75, "open_positions": 0},
        ]
        self.metrics = {
            "net_profit": 3.75,
            "gross_profit": 4.5,
            "total_costs": 0.75,
            "win_rate": 0.6667,
            "profit_factor": 2.0,
            "max_drawdown": {"amount": 0.5, "percent": 0.005},
            "max_consecutive_losses": 1,
            "average_win": 1.5,
            "average_loss": -0.75,
            "average_trade": 1.25,
            "trades": len(self.trades),
            "wins": buy,
            "losses": sell,
            "orders": {"placed": 4, "filled": 3, "cancelled_refresh": 0},
            "monthly": {"2024-01": {"trades": 3, "net_pnl": 3.75, "wins": 2}},
            "cost_breakdown": {"spread": 0.75, "commission": 0.0, "slippage": 0.0, "swap": 0.0},
        }
        self.missing_settings: tuple[str, ...] = ()
        self.performance_valid = True
        self.warnings = warnings if warnings is not None else (
            "Commission is NOT modelled (no broker schedule configured).",
        )
        self.label = "manual-ui"

    def to_dict(self) -> dict[str, Any]:
        return {
            "label": self.label,
            "instrument": "XAUUSD",
            "settings": {},
            "start": "2024-01-01 00:00:00",
            "end": "2024-03-31 23:59:59",
            "bars": self.bars,
            "cycles": self.cycles,
            "evaluations": self.evaluations,
            "order_events": self.order_events,
            "trades": [trade.to_dict() for trade in self.trades],
            "metrics": self.metrics,
            "equity_curve": self.equity_curve,
            "ambiguous_details": [],
            "missing_settings": list(self.missing_settings),
            "performance_valid": self.performance_valid,
            "warnings": list(self.warnings),
        }


@dataclass
class RecordingEngine:
    """An engine adapter that records calls and can block or raise."""

    adapter: EngineAdapter
    calls: dict[str, Any]
    gate: threading.Event | None = None

    def wait_for_run_start(self, timeout: float = 10.0) -> bool:
        return self.calls.get("started", threading.Event()).wait(timeout)


def make_engine(
    *,
    result: Any | None = None,
    error: BaseException | None = None,
    gate: threading.Event | None = None,
    reached: threading.Event | None = None,
    load_error: BaseException | None = None,
) -> RecordingEngine:
    calls: dict[str, Any] = {"started": threading.Event()}

    def load_candles(path: Path) -> list[Any]:
        calls["dataset"] = Path(path)
        if load_error is not None:
            raise load_error
        return [SimpleNamespace(open_time=datetime(2024, 1, 1))]

    def prepare(candles: Any, settings: Any) -> Any:
        calls["prepared"] = True
        return "prepared-levels"

    def run(
        candles: Any,
        settings: Any,
        *,
        start: Any = None,
        end: Any = None,
        prepared: Any = None,
        label: str = "",
        **extra: Any,
    ) -> Any:
        calls["settings"] = settings
        calls["start"] = start
        calls["end"] = end
        calls["prepared"] = prepared
        calls["label"] = label
        calls["event_sink"] = extra.get("event_sink")
        if calls["event_sink"] is not None:
            calls["event_sink"].emit(
                "FAKE_ENGINE_REPLAY",
                source_system="test_engine",
                payload={"fake": True},
            )
        calls["started"].set()
        if reached is not None:
            reached.set()
        if gate is not None:
            gate.wait(30)
        if error is not None:
            raise error
        return result if result is not None else FakeResult()

    def write_trades(trades: Any, path: Path) -> Path:
        rows = ["trade_number,side,net_pnl"]
        for index, trade in enumerate(trades, start=1):
            rows.append(f"{index},{trade.side},{getattr(trade, 'net_pnl', 0)}")
        Path(path).write_text("\n".join(rows) + "\n", encoding="utf-8")
        return Path(path)

    def write_equity(curve: Any, path: Path) -> Path:
        rows = ["time,balance,equity"]
        for point in curve:
            rows.append(f"{point['time']},{point['balance']},{point['equity']}")
        Path(path).write_text("\n".join(rows) + "\n", encoding="utf-8")
        return Path(path)

    adapter = EngineAdapter(
        load_settings=load_settings,
        load_candles=load_candles,
        prepare=prepare,
        run=run,
        write_trades=write_trades,
        write_equity=write_equity,
    )
    return RecordingEngine(adapter=adapter, calls=calls, gate=gate)


# ---------------------------------------------------------------------------
# HTTP helpers
# ---------------------------------------------------------------------------


def http(
    url: str,
    *,
    method: str = "GET",
    body: Any = None,
    headers: dict[str, str] | None = None,
    raw_body: bytes | None = None,
    timeout: float = 20.0,
) -> tuple[int, dict[str, str], bytes]:
    payload = raw_body
    request_headers = dict(headers or {})
    if body is not None:
        payload = json.dumps(body).encode("utf-8")
        request_headers.setdefault("Content-Type", "application/json")
    request = urllib.request.Request(url, data=payload, headers=request_headers, method=method)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.status, dict(response.headers), response.read()
    except urllib.error.HTTPError as error:
        return error.code, dict(error.headers), error.read()


def json_body(raw: bytes) -> Any:
    return json.loads(raw.decode("utf-8"))
