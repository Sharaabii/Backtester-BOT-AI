"""Order intent construction and deterministic order planning.

Confirmed direction rule: an eligible level *above* the current market price
produces a SELL limit; an eligible level *below* the market produces a BUY
limit. Placement picks the nearest two eligible candidates on each side, which
satisfies the combined pending cap of four.

No order is ever built from an unresolved setting. Order ids are derived from
the candidate key and side, so a restart can never create a duplicate.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Iterable, Sequence

from .config import Settings
from .eligibility import Evaluation
from .reasons import ReasonCode
from .risk import (
    Side,
    limit_price,
    stop_loss_price,
    take_profit_price,
)

# How many candidates per side are selected at placement.
PER_SIDE_SELECTION = 2


def order_id_for(candidate_key: str, side: Side | str, cycle_id: str | None = None) -> str:
    """Stable id: cycle identity plus candidate identity plus side.

    Including the cycle identity means a candidate that reappears after a level
    refresh gets a fresh order id, so it is never confused with the cancelled
    order of the previous cycle. Within one cycle the id stays deterministic.
    """
    side_text = str(side).upper()
    if cycle_id:
        return f"{cycle_id}|{candidate_key}|{side_text}"
    return f"{candidate_key}|{side_text}"


@dataclass(frozen=True)
class PendingOrder:
    order_id: str
    cycle_id: str
    candidate_key: str
    kind: str
    side: str
    entry_price: float
    stop_loss: float
    take_profit: float
    lot_size: float
    reference_price: float
    monthly_level_id: str | None = None
    weekly_level_id: str | None = None

    def to_dict(self) -> dict[str, object]:
        return {
            "order_id": self.order_id,
            "cycle_id": self.cycle_id,
            "candidate_key": self.candidate_key,
            "kind": self.kind,
            "side": self.side,
            "entry_price": self.entry_price,
            "stop_loss": self.stop_loss,
            "take_profit": self.take_profit,
            "lot_size": self.lot_size,
            "reference_price": self.reference_price,
            "monthly_level_id": self.monthly_level_id,
            "weekly_level_id": self.weekly_level_id,
        }

    @classmethod
    def from_dict(cls, payload: dict[str, object]) -> "PendingOrder":
        return cls(
            order_id=str(payload["order_id"]),
            cycle_id=str(payload["cycle_id"]),
            candidate_key=str(payload["candidate_key"]),
            kind=str(payload["kind"]),
            side=str(payload["side"]),
            entry_price=float(payload["entry_price"]),
            stop_loss=float(payload["stop_loss"]),
            take_profit=float(payload["take_profit"]),
            lot_size=float(payload["lot_size"]),
            reference_price=float(payload["reference_price"]),
            monthly_level_id=(
                str(payload["monthly_level_id"])
                if payload.get("monthly_level_id") is not None
                else None
            ),
            weekly_level_id=(
                str(payload["weekly_level_id"])
                if payload.get("weekly_level_id") is not None
                else None
            ),
        )


@dataclass(frozen=True)
class OrderPlan:
    orders: tuple[PendingOrder, ...] = ()
    blockers: tuple[ReasonCode, ...] = ()
    skipped: tuple[tuple[str, ReasonCode], ...] = ()
    selected: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, object]:
        return {
            "orders": [order.to_dict() for order in self.orders],
            "blockers": [blocker.value for blocker in self.blockers],
            "selected": list(self.selected),
            "skipped": [
                {"candidate_key": key, "reason": reason.value}
                for key, reason in self.skipped
            ],
        }


def build_order(
    evaluation: Evaluation,
    side: Side,
    reference: float,
    cycle_id: str,
    settings: Settings,
) -> PendingOrder:
    """Build one limit order with its stop loss and take profit."""
    orders = settings.orders
    entry = limit_price(
        reference,
        side,
        orders.buy_offset_price,
        orders.sell_offset_price,
        settings.price_decimals,
    )
    return PendingOrder(
        order_id=order_id_for(evaluation.candidate.key, side, cycle_id),
        cycle_id=cycle_id,
        candidate_key=evaluation.candidate.key,
        kind=evaluation.candidate.kind.value,
        side=side.value,
        entry_price=entry,
        stop_loss=stop_loss_price(
            entry, side, orders.stop_loss_pips, settings.price_decimals
        ),
        take_profit=take_profit_price(
            entry, side, orders.take_profit_pips, settings.price_decimals
        ),
        lot_size=orders.lot_size,
        reference_price=reference,
        monthly_level_id=(
            evaluation.candidate.monthly.level_id
            if evaluation.candidate.monthly
            else None
        ),
        weekly_level_id=(
            evaluation.candidate.weekly.level_id
            if evaluation.candidate.weekly
            else None
        ),
    )


def _unique(reasons: Iterable[ReasonCode]) -> tuple[ReasonCode, ...]:
    seen: list[ReasonCode] = []
    for reason in reasons:
        if reason not in seen:
            seen.append(reason)
    return tuple(seen)


def select_sides(
    accepted: Sequence[Evaluation], market_price: float
) -> dict[Side, list[tuple[float, float, Evaluation]]]:
    """Nearest eligible candidates above (SELL) and below (BUY) the market.

    Returns ``{side: [(distance, reference_price, evaluation), ...]}`` sorted
    nearest first. Distance is measured from the market price to the candidate
    reference, so selection never depends on the offset.
    """
    above: list[tuple[float, float, Evaluation]] = []
    below: list[tuple[float, float, Evaluation]] = []
    for evaluation in accepted:
        reference = evaluation.reference_price
        if reference is None:
            continue
        distance = reference - market_price
        if distance > 0:
            above.append((distance, reference, evaluation))
        elif distance < 0:
            below.append((-distance, reference, evaluation))
        # A candidate exactly at the market price is neither above nor below
        # and is therefore skipped (documented in the strategy specification).

    above.sort(key=lambda item: (item[0], item[2].candidate.key))
    below.sort(key=lambda item: (item[0], item[2].candidate.key))
    return {
        Side.SELL: above[:PER_SIDE_SELECTION],
        Side.BUY: below[:PER_SIDE_SELECTION],
    }


def plan_orders(
    evaluations: Sequence[Evaluation],
    settings: Settings,
    cycle_id: str,
    *,
    market_price: float | None,
    existing_order_ids: Iterable[str] = (),
    pending_count: int = 0,
    open_count: int = 0,
) -> OrderPlan:
    """Plan orders for one cycle under the confirmed direction and cap rules."""
    if market_price is None:
        return OrderPlan(blockers=(ReasonCode.MARKET_PRICE_UNAVAILABLE,))

    blockers: list[ReasonCode] = []
    skipped: list[tuple[str, ReasonCode]] = []
    accepted = [evaluation for evaluation in evaluations if evaluation.eligible]
    if not accepted:
        return OrderPlan()

    reference_less = [
        evaluation for evaluation in accepted if evaluation.reference_price is None
    ]
    for evaluation in reference_less:
        skipped.append(
            (
                evaluation.candidate.key,
                ReasonCode.CONFLUENCE_ENTRY_REFERENCE_UNDEFINED,
            )
        )

    if open_count >= settings.orders.max_open_positions:
        return OrderPlan(blockers=(ReasonCode.OPEN_POSITION_LIMIT_REACHED,))

    slots = settings.orders.max_pending_orders - pending_count
    if slots <= 0:
        return OrderPlan(blockers=(ReasonCode.PENDING_ORDER_LIMIT_REACHED,))

    permitted = (
        set(settings.strategy.order_sides)
        if settings.strategy.order_sides is not None
        else {"BUY", "SELL"}
    )
    selection = select_sides(accepted, market_price)

    existing = set(existing_order_ids)
    orders: list[PendingOrder] = []
    selected: list[str] = []
    planned_zones: set[tuple[str, str | None, str | None, str]] = set()

    # Buy side first: a deterministic tie-break between equidistant levels.
    for side in (Side.BUY, Side.SELL):
        if side.value not in permitted:
            for _, _, evaluation in selection[side]:
                skipped.append((evaluation.candidate.key, ReasonCode.ORDER_SIDE_BLOCKED))
            continue
        for _, reference, evaluation in selection[side]:
            if slots <= 0:
                skipped.append(
                    (evaluation.candidate.key, ReasonCode.PENDING_ORDER_LIMIT_REACHED)
                )
                continue
            order = build_order(evaluation, side, reference, cycle_id, settings)
            if order.order_id in existing:
                skipped.append((evaluation.candidate.key, ReasonCode.DUPLICATE_ORDER))
                continue
            zone_key: tuple[str, str | None, str | None, str] | None = None
            if evaluation.candidate.key.startswith("confluence|"):
                zone_key = (
                    cycle_id,
                    evaluation.candidate.monthly.level_id if evaluation.candidate.monthly else None,
                    evaluation.candidate.weekly.level_id if evaluation.candidate.weekly else None,
                    side.value,
                )
                if zone_key in planned_zones:
                    skipped.append((evaluation.candidate.key, ReasonCode.DUPLICATE_ORDER))
                    continue
            # A limit must sit on the correct side of the market to be valid.
            invalid = (
                order.entry_price >= market_price
                if side is Side.BUY
                else order.entry_price <= market_price
            )
            if invalid:
                skipped.append(
                    (evaluation.candidate.key, ReasonCode.LIMIT_PRICE_ON_WRONG_SIDE)
                )
                continue
            orders.append(order)
            selected.append(order.order_id)
            if zone_key is not None:
                planned_zones.add(zone_key)
            slots -= 1

    if slots == 0 and pending_count + len(orders) >= settings.orders.max_pending_orders:
        blockers.append(ReasonCode.PENDING_ORDER_LIMIT_REACHED)

    return OrderPlan(
        orders=tuple(orders),
        blockers=_unique(blockers),
        skipped=tuple(skipped),
        selected=tuple(selected),
    )
