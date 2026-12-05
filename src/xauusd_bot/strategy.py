"""Strategy controller: levels -> confluence -> eligibility -> order plan.

The controller is pure: it never touches the broker or disk. The same object is
used by backtesting, paper replay and live execution.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Sequence

from .confluence import ConfluenceResult, build_candidates
from .config import Settings
from .eligibility import EligibilityEngine, Evaluation
from .levels import LevelSet, last_closed_levels
from .market_data import Candle, Timeframe
from .orders import OrderPlan, plan_orders
from .reasons import ReasonCode
from .state import BotState


def cycle_identity(monthly: LevelSet, weekly: LevelSet) -> str:
    return f"{monthly.period}/{weekly.period}"


@dataclass(frozen=True)
class RefreshPlan:
    previous_cycle_id: str | None
    cancelled_order_ids: tuple[str, ...]
    close_position_tickets: tuple[str, ...]
    kept_position_tickets: tuple[str, ...]
    blocked_reasons: tuple[ReasonCode, ...] = ()

    def to_dict(self) -> dict[str, object]:
        return {
            "previous_cycle_id": self.previous_cycle_id,
            "cancelled_order_ids": list(self.cancelled_order_ids),
            "close_position_tickets": list(self.close_position_tickets),
            "kept_position_tickets": list(self.kept_position_tickets),
            "blocked_reasons": [reason.value for reason in self.blocked_reasons],
        }


@dataclass(frozen=True)
class CycleResult:
    as_of: datetime
    cycle_id: str | None
    monthly: LevelSet | None
    weekly: LevelSet | None
    confluence: ConfluenceResult | None
    evaluations: tuple[Evaluation, ...]
    order_plan: OrderPlan | None
    refresh: RefreshPlan | None
    blocked_reasons: tuple[ReasonCode, ...]
    missing_settings: tuple[str, ...]
    market_price: float | None = None

    @property
    def accepted(self) -> tuple[Evaluation, ...]:
        return tuple(item for item in self.evaluations if item.eligible)

    @property
    def rejected(self) -> tuple[Evaluation, ...]:
        return tuple(item for item in self.evaluations if not item.eligible)

    def to_dict(self) -> dict[str, object]:
        return {
            "as_of": self.as_of.isoformat(sep=" "),
            "cycle_id": self.cycle_id,
            "market_price": self.market_price,
            "monthly": self.monthly.to_dict() if self.monthly else None,
            "weekly": self.weekly.to_dict() if self.weekly else None,
            "confluence": self.confluence.to_dict() if self.confluence else None,
            "evaluations": [item.to_dict() for item in self.evaluations],
            "order_plan": self.order_plan.to_dict() if self.order_plan else None,
            "refresh": self.refresh.to_dict() if self.refresh else None,
            "blocked_reasons": [reason.value for reason in self.blocked_reasons],
            "missing_settings": list(self.missing_settings),
        }


def _unique(reasons: Sequence[ReasonCode]) -> tuple[ReasonCode, ...]:
    ordered: list[ReasonCode] = []
    for reason in reasons:
        if reason not in ordered:
            ordered.append(reason)
    return tuple(ordered)


class Strategy:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self._eligibility = EligibilityEngine(
            confluence_entry_reference=settings.strategy.confluence_entry_reference,
            line_credit_ownership=settings.strategy.line_credit_ownership,
        )

    def evaluate(
        self,
        monthly_candles: Sequence[Candle],
        weekly_candles: Sequence[Candle],
        as_of: datetime,
        state: BotState,
        market_price: float | None = None,
    ) -> CycleResult:
        monthly = last_closed_levels(
            monthly_candles, Timeframe.MONTHLY, self.settings.instrument, as_of
        )
        weekly = last_closed_levels(
            weekly_candles, Timeframe.WEEKLY, self.settings.instrument, as_of
        )
        return self.evaluate_levels(monthly, weekly, as_of, state, market_price)

    def evaluate_levels(
        self,
        monthly: LevelSet | None,
        weekly: LevelSet | None,
        as_of: datetime,
        state: BotState,
        market_price: float | None = None,
    ) -> CycleResult:
        """Evaluate pre-computed level sets (used by the backtest replay)."""
        missing = self.settings.missing_settings()
        if monthly is None or weekly is None:
            return CycleResult(
                as_of=as_of,
                cycle_id=None,
                monthly=monthly,
                weekly=weekly,
                confluence=None,
                evaluations=(),
                order_plan=None,
                refresh=None,
                blocked_reasons=(ReasonCode.NO_COMPLETED_CANDLES,),
                missing_settings=missing,
                market_price=market_price,
            )

        cycle_id = cycle_identity(monthly, weekly)
        refresh = self._refresh_plan(cycle_id, state)

        confluence = build_candidates(
            monthly,
            weekly,
            self.settings.strategy.confluence_tolerance_pips,
        )
        evaluations = self._eligibility.evaluate(
            confluence.candidates, state.used_line_ids(), market_price
        )

        blockers: list[ReasonCode] = list(confluence.blocked_reasons)
        if refresh is not None:
            blockers.extend(refresh.blocked_reasons)

        order_plan: OrderPlan | None = None
        if not blockers:
            pending_count, open_count = self._effective_counts(state, refresh)
            order_plan = plan_orders(
                evaluations,
                self.settings,
                cycle_id,
                market_price=market_price,
                existing_order_ids=state.pending_order_ids(),
                pending_count=pending_count,
                open_count=open_count,
            )
            blockers.extend(order_plan.blockers)

        return CycleResult(
            as_of=as_of,
            cycle_id=cycle_id,
            monthly=monthly,
            weekly=weekly,
            confluence=confluence,
            evaluations=evaluations,
            order_plan=order_plan,
            refresh=refresh,
            blocked_reasons=_unique(blockers),
            missing_settings=missing,
            market_price=market_price,
        )

    @staticmethod
    def _effective_counts(
        state: BotState, refresh: RefreshPlan | None
    ) -> tuple[int, int]:
        """Counts after the refresh is applied: stale orders are always cancelled."""
        if refresh is None:
            return len(state.pending_orders), len(state.open_positions)
        open_count = len(state.open_positions)
        if refresh.close_position_tickets:
            open_count -= len(refresh.close_position_tickets)
        return 0, max(open_count, 0)

    def _refresh_plan(self, cycle_id: str, state: BotState) -> RefreshPlan | None:
        if state.cycle_id is None or state.cycle_id == cycle_id:
            return None

        cancelled = tuple(sorted(state.pending_orders))
        policy = (self.settings.strategy.refresh_position_policy or "close_all").lower()
        tickets = tuple(sorted(state.open_positions))
        blocked: list[ReasonCode] = []
        close_tickets: tuple[str, ...] = ()
        kept_tickets: tuple[str, ...] = ()

        if tickets:
            if policy != "close_all":
                blocked.append(ReasonCode.REFRESH_POSITION_POLICY_UNDEFINED)
                kept_tickets = tickets
            else:
                close_tickets = tickets

        return RefreshPlan(
            previous_cycle_id=state.cycle_id,
            cancelled_order_ids=cancelled,
            close_position_tickets=close_tickets,
            kept_position_tickets=kept_tickets,
            blocked_reasons=tuple(blocked),
        )

    def record_cycle(
        self,
        state: BotState,
        result: CycleResult,
        *,
        positions_closed: bool = True,
        cancel_failed: bool = False,
    ) -> bool:
        """Persist the cycle snapshot and newly planned orders into ``state``.

        Returns ``True`` when the cycle was activated, ``False`` when a refresh
        left positions open, could not confirm every pending order cancelled, or
        otherwise failed, so the new cycle must not start.
        """
        if result.cycle_id is None or result.monthly is None or result.weekly is None:
            return False
        refresh = result.refresh
        # Fail closed: an unconfirmed cancel means a stale order may still fill,
        # so the new cycle must not start and the old operational state stays.
        if cancel_failed:
            return False
        # If a refresh left positions open (kept tickets) or failed, do not
        # activate the new cycle and do not reset operational state.
        if not positions_closed:
            return False
        if refresh is not None and (
            refresh.kept_position_tickets or refresh.blocked_reasons
        ):
            return False
        if refresh is not None:
            # A completed refresh discards the previous cycle's operational
            # state: used lines (per direction), pending orders, open positions,
            # candidates and duplicate-detection (cycle-scoped order ids) all
            # reset. Historical trade/audit data is preserved.
            state.used_lines.clear()
            state.pending_orders.clear()
            state.open_positions.clear()
            state.broker_orders.clear()
        state.cycle_id = result.cycle_id
        state.monthly_period = result.monthly.period
        state.weekly_period = result.weekly.period
        state.candidates = [evaluation.to_dict() for evaluation in result.evaluations]
        if result.order_plan is not None:
            for order in result.order_plan.orders:
                state.add_order(order)
        return True
