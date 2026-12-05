"""Centralised price/pip conversion and money math.

Pip convention (fixed): 1 XAUUSD pip = 0.10 price units, so 10 pips = 1.00.
Every module converts pips through these helpers; no other module divides or
multiplies by the pip size.
"""

from __future__ import annotations

from enum import StrEnum

PIP_SIZE = 0.10
PIPS_PER_PRICE_UNIT = 1.0 / PIP_SIZE  # 10 pips per 1.00 price unit


class Side(StrEnum):
    BUY = "BUY"
    SELL = "SELL"

    @property
    def sign(self) -> int:
        return 1 if self is Side.BUY else -1

    def opposite(self) -> "Side":
        return Side.SELL if self is Side.BUY else Side.BUY


class RiskError(ValueError):
    """Raised when an order or its money math is invalid."""


def price_to_pips(price_distance: float) -> float:
    """Convert a price distance into XAUUSD pips."""
    return price_distance / PIP_SIZE


def pips_to_price(pips: float) -> float:
    """Convert XAUUSD pips into a price distance."""
    return pips * PIP_SIZE


def round_price(price: float, decimals: int) -> float:
    return round(price, decimals)


def limit_price(
    reference_price: float,
    side: Side,
    buy_offset_price: float,
    sell_offset_price: float,
    price_decimals: int,
) -> float:
    """BUY limit sits ``buy_offset_price`` above its reference; SELL below."""
    offset = buy_offset_price if side is Side.BUY else sell_offset_price
    price = reference_price + offset if side is Side.BUY else reference_price - offset
    return round_price(price, price_decimals)


def stop_loss_price(
    entry_price: float, side: Side, stop_loss_pips: float, price_decimals: int
) -> float:
    distance = pips_to_price(stop_loss_pips)
    price = entry_price - distance if side is Side.BUY else entry_price + distance
    return round_price(price, price_decimals)


def take_profit_price(
    entry_price: float, side: Side, take_profit_pips: float, price_decimals: int
) -> float:
    distance = pips_to_price(take_profit_pips)
    price = entry_price + distance if side is Side.BUY else entry_price - distance
    return round_price(price, price_decimals)


def price_move(entry_price: float, exit_price: float, side: Side) -> float:
    """Signed favourable price movement."""
    return (exit_price - entry_price) * side.sign


def gross_pnl(
    entry_price: float,
    exit_price: float,
    side: Side,
    lot_size: float,
    contract_size: float,
) -> float:
    """Gross P/L in account currency, before any trading costs."""
    return price_move(entry_price, exit_price, side) * lot_size * contract_size


def money_at_risk(
    stop_loss_pips: float, lot_size: float, contract_size: float
) -> float:
    return pips_to_price(stop_loss_pips) * lot_size * contract_size


def modelled_costs(
    lot_size: float,
    contract_size: float,
    spread_price: float | None,
    commission_per_lot: float | None,
) -> float:
    """Known costs for one round turn; unset costs contribute nothing."""
    total = 0.0
    if spread_price is not None:
        total += spread_price * lot_size * contract_size
    if commission_per_lot is not None:
        total += commission_per_lot * lot_size
    return total


def assert_positive(name: str, value: float) -> None:
    if value <= 0:
        raise RiskError(f"{name} must be positive, got {value}")
