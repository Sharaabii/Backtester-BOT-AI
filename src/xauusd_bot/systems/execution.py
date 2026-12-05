"""Execution-system boundary around a simulation or live Broker adapter.

The trading system never receives this object. The replay orchestrator owns it
and sends order intents to it after the decision system has completed.
"""

from __future__ import annotations

from datetime import datetime
import inspect
from typing import Any

from ..broker import Broker, PaperBroker
from ..config import Settings


class ExecutionSystem:
    """Broker lifecycle façade with a stable seam for Paper/MT5 adapters.

    Broker operations are deliberately delegated rather than reimplemented:
    order matching, Bid/Ask rules, conservative OHLC handling, costs and EOD
    behavior remain authoritative in the existing broker adapter.
    """

    def __init__(self, broker: Broker) -> None:
        self._broker = broker

    @classmethod
    def simulation(cls, settings: Settings) -> "ExecutionSystem":
        return cls(PaperBroker(settings))

    @property
    def adapter(self) -> Broker:
        return self._broker

    @property
    def adapter_name(self) -> str:
        return type(self._broker).__name__

    # Explicit execution API used by the replay orchestrator. The broker owns
    # the matching/accounting semantics; this façade owns the system boundary.
    def place_limit_order(self, order):
        return self._broker.place_limit_order(order)

    def cancel_order(self, ticket: str):
        return self._broker.cancel_order(ticket)

    def is_pending(self, ticket: str):
        return self._broker.is_pending(ticket)

    def close_position(self, ticket: str, price: float, when: datetime, reason: str, **kwargs):
        return self._broker.close_position(ticket, price, when, reason, **kwargs)

    def close_all(self, price: float, when: datetime, reason: str, **kwargs):
        return self._broker.close_all(price, when, reason, **kwargs)

    def process_bar(self, candle, *, fill_observer=None):
        # Preserve compatibility with small broker adapters and test doubles
        # that implement the original one-argument process_bar contract.
        parameters = inspect.signature(self._broker.process_bar).parameters
        if "fill_observer" in parameters:
            return self._broker.process_bar(candle, fill_observer=fill_observer)
        return self._broker.process_bar(candle)

    def accrue_swap(self, when: datetime):
        return self._broker.accrue_swap(when)

    def pending_orders(self):
        return self._broker.pending_orders()

    def open_positions(self):
        return self._broker.open_positions()

    def size(self) -> int:
        return self._broker.size()

    def equity(self, candle=None) -> float:
        return self._broker.equity(candle)

    @property
    def balance(self) -> float:
        return self._broker.balance

    @property
    def ambiguous_executions(self) -> int:
        return self._broker.ambiguous_executions

    @property
    def ambiguous_details(self):
        return self._broker.ambiguous_details

    @property
    def entry_candle_tp_ignored(self) -> int:
        return self._broker.entry_candle_tp_ignored

    @property
    def entry_candle_deferred(self) -> int:
        return self._broker.entry_candle_deferred

    @property
    def gap_fills(self) -> int:
        return self._broker.gap_fills

    def _bid(self, price: float) -> float:
        return self._broker._bid(price)

    def _ask(self, price: float) -> float:
        return self._broker._ask(price)

    @property
    def _data_kind(self):
        return self._broker._data_kind

    def __getattr__(self, name: str) -> Any:
        return getattr(self._broker, name)

    def to_dict(self) -> dict[str, object]:
        return {
            "system": "execution",
            "adapter": self.adapter_name,
            "mode": "simulation" if isinstance(self._broker, PaperBroker) else "broker_adapter",
            "trading_system_has_broker_access": False,
        }
