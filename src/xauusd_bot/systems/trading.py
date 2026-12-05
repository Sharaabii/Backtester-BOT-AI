"""Trading decision system: consumes numeric lines and emits order intents."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from ..config import Settings
from ..orders import PendingOrder
from ..state import BotState
from ..strategy import CycleResult, Strategy
from .contracts import LineBook


@dataclass(frozen=True)
class StrategyDecision:
    """A strategy result plus the exact numeric line snapshots it consumed."""

    cycle: CycleResult
    monthly_snapshot_id: str | None
    weekly_snapshot_id: str | None

    @property
    def order_intents(self) -> tuple[PendingOrder, ...]:
        if self.cycle.order_plan is None:
            return ()
        return tuple(self.cycle.order_plan.orders)

    def to_dict(self) -> dict[str, object]:
        payload = self.cycle.to_dict()
        payload["line_snapshots_used"] = {
            "monthly": self.monthly_snapshot_id,
            "weekly": self.weekly_snapshot_id,
        }
        payload["order_intents"] = [order.to_dict() for order in self.order_intents]
        payload["decision_system"] = "numeric_line_consumer"
        return payload


class TradingSystem:
    """Pure decision boundary; no file, chart, or broker access is provided."""

    def __init__(self, settings: Settings, strategy_engine: Strategy | None = None) -> None:
        # Injection is intentionally supported for deterministic failure-path
        # tests and alternate, explicitly selected decision engines.
        self._strategy = strategy_engine if strategy_engine is not None else Strategy(settings)

    def evaluate(
        self,
        lines: LineBook,
        as_of: datetime,
        state: BotState,
        *,
        market_price: float | None = None,
    ) -> StrategyDecision:
        monthly, weekly = lines.require_numeric_levels()
        result = self._strategy.evaluate_levels(
            monthly, weekly, as_of, state, market_price=market_price
        )
        ids = lines.snapshot_ids()
        return StrategyDecision(
            cycle=result,
            monthly_snapshot_id=ids["monthly"],
            weekly_snapshot_id=ids["weekly"],
        )

    def record_decision(
        self,
        state: BotState,
        decision: StrategyDecision,
        *,
        positions_closed: bool = True,
        cancel_failed: bool = False,
    ) -> bool:
        """Commit an accepted cycle to state; never performs broker operations."""
        return self._strategy.record_cycle(
            state,
            decision.cycle,
            positions_closed=positions_closed,
            cancel_failed=cancel_failed,
        )
