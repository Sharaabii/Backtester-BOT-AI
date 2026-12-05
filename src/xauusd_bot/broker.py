"""Broker integration.

The paper broker is a deterministic *bar* execution simulator used by both the
historical backtest and paper replay. The MetaTrader 5 adapter exists only for
explicitly configured live use and refuses to initialize otherwise; it is not
part of the current development phase.

Execution model (documented, conservative)
------------------------------------------
* The CSV series is one quote side only. ``backtest.input_price_series`` says
  which one (default ``bid``); the other side is reconstructed with the
  configured fixed spread, so the simulator never pretends a spread of zero
  unless it is explicitly configured as zero.
* A BUY limit fills when the *ask* trades at or below its price; a SELL limit
  fills when the *bid* trades at or above its price.
* A long position exits on the *bid*; a short position exits on the *ask*.
* A market exit uses an explicit quote of its own bar: a cycle refresh exits at
  the bar's *open* (BUY: bid open, SELL: ask open), while the end-of-data
  flatten exits at its *close* (BUY: bid close, SELL: ask close).
* A bar that opens beyond a bracket level fills at the open (gap fill), which
  can be worse than the bracket price. Opening exactly at the limit is a normal
  fill at the limit, not a gap; only a strict pass through it is a gap.
* If a single bar touches both the stop loss and the take profit, the stop
  loss is assumed first (``same_bar_policy: stop_first``) and the execution is
  counted as ambiguous. The favourable outcome is never assumed.
* A position filled on a bar is only bracket-checked against that bar's
  high/low, never against its open, because the open precedes the fill.
* BidAsk candles carry both quotes, so their spread is already inside the
  prices and is never charged again. A BidAsk position must be closed with its
  bar; closing it without one would fall back to the fixed-spread
  reconstruction and charge the spread twice, so the broker rejects that.
* Single-price ``Candle`` and ``BidAskCandle`` input cannot be mixed in one
  run: the broker rejects a data set that changes quote type mid-stream.
"""

from __future__ import annotations

import os
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, date, time, timedelta, timezone
from zoneinfo import ZoneInfo
from enum import StrEnum
from typing import Callable, Protocol, Sequence

from .config import Settings
from .market_data import Candle, BidAskCandle
from .orders import PendingOrder
from .reasons import (
    EXIT_CYCLE_REFRESH,
    EXIT_END_OF_DATA,
    EXIT_EOD_EARLY_CLOSE,
    EXIT_EOD_SESSION_CLOSE,
    EXIT_STOP_LOSS,
    EXIT_TAKE_PROFIT,
)
from .risk import Side
from .state import OpenPosition

# Reasons whose exit is a market order and therefore slips.
_MARKET_EXITS = (
    EXIT_STOP_LOSS,
    EXIT_CYCLE_REFRESH,
    EXIT_END_OF_DATA,
    EXIT_EOD_SESSION_CLOSE,
    EXIT_EOD_EARLY_CLOSE,
)


class ExitPriceBasis(StrEnum):
    """Which quote of the closing bar a market exit is priced from."""

    OPEN = "open"  # cycle refresh: the exit happens at the bar's open
    CLOSE = "close"  # end-of-data flatten: the exit happens at the bar's close


class BrokerError(RuntimeError):
    """Raised when a broker action cannot be performed safely."""


class CancelOutcome(StrEnum):
    """Result of a cancel request, distinct from merely calling it.

    ``CANCELLED``            the order was pending and is now cancelled.
    ``ALREADY_TERMINAL``     the order is provably no longer pending (it was
                             already cancelled, filled or closed).
    ``STILL_PENDING``        the order is still live after the request.
    ``UNKNOWN``              the broker could not confirm the order's state.

    Only ``CANCELLED`` and ``ALREADY_TERMINAL`` prove the order can no longer
    fill; the other two must be treated as a failed refresh.
    """

    CANCELLED = "CANCELLED"
    ALREADY_TERMINAL = "ALREADY_TERMINAL"
    STILL_PENDING = "STILL_PENDING"
    UNKNOWN = "UNKNOWN"

    @property
    def is_confirmed_gone(self) -> bool:
        return self in (CancelOutcome.CANCELLED, CancelOutcome.ALREADY_TERMINAL)


@dataclass(frozen=True)
class ClosedTrade:
    order_id: str
    ticket: str
    kind: str
    candidate_key: str
    side: str
    lot_size: float
    entry_price: float
    stop_loss: float
    take_profit: float
    entry_time: datetime
    exit_time: datetime
    exit_price: float
    exit_reason: str
    gross_pnl: float
    costs: float
    net_pnl: float
    spread_cost: float = 0.0
    commission: float = 0.0
    slippage_cost: float = 0.0
    swap_cost: float = 0.0
    ambiguous: bool = False
    reference_price: float | None = None
    cycle_id: str | None = None
    monthly_level_id: str | None = None
    weekly_level_id: str | None = None
    #: True when the position was closed inside the candle that opened it by the
    #: conservative entry-candle stop policy.  Never set for take profits.
    entry_candle_exit: bool = False

    @property
    def duration_seconds(self) -> float:
        return (self.exit_time - self.entry_time).total_seconds()

    @property
    def outcome(self) -> str:
        if self.net_pnl > 0:
            return "WIN"
        if self.net_pnl < 0:
            return "LOSS"
        return "BREAKEVEN"

    def to_dict(self) -> dict[str, object]:
        return {
            "order_id": self.order_id,
            "ticket": self.ticket,
            "cycle_id": self.cycle_id,
            "kind": self.kind,
            "candidate_key": self.candidate_key,
            "side": self.side,
            "lot_size": self.lot_size,
            "reference_price": self.reference_price,
            "entry_price": self.entry_price,
            "stop_loss": self.stop_loss,
            "take_profit": self.take_profit,
            "entry_time": self.entry_time.isoformat(sep=" "),
            "exit_time": self.exit_time.isoformat(sep=" "),
            "exit_price": self.exit_price,
            "exit_reason": self.exit_reason,
            "gross_pnl": round(self.gross_pnl, 6),
            "spread_cost": round(self.spread_cost, 6),
            "commission": round(self.commission, 6),
            "slippage_cost": round(self.slippage_cost, 6),
            "swap_cost": round(self.swap_cost, 6),
            "costs": round(self.costs, 6),
            "net_pnl": round(self.net_pnl, 6),
            "outcome": self.outcome,
            "ambiguous": self.ambiguous,
            "duration_seconds": self.duration_seconds,
            "monthly_level_id": self.monthly_level_id,
            "weekly_level_id": self.weekly_level_id,
            "entry_candle_exit": self.entry_candle_exit,
        }


@dataclass(frozen=True)
class Fill:
    order_id: str
    ticket: str
    side: str
    price: float
    time: datetime
    lot_size: float
    requested_price: float = 0.0
    gap: bool = False

    def to_dict(self) -> dict[str, object]:
        return {
            "order_id": self.order_id,
            "ticket": self.ticket,
            "side": self.side,
            "price": self.price,
            "requested_price": self.requested_price,
            "time": self.time.isoformat(sep=" "),
            "lot_size": self.lot_size,
            "gap": self.gap,
        }


@dataclass
class BarEvents:
    fills: list[Fill]
    exits: list[ClosedTrade]


class Broker(Protocol):
    def place_limit_order(self, order: PendingOrder) -> str: ...

    def cancel_order(self, ticket: str) -> CancelOutcome: ...

    def close_position(
        self, ticket: str, price: float, when: datetime, reason: str
    ) -> ClosedTrade | None: ...

    def pending_orders(self) -> tuple[PendingOrder, ...]: ...

    def open_positions(self) -> tuple[OpenPosition, ...]: ...


@dataclass
class _PaperPosition:
    ticket: str
    order: PendingOrder
    entry_price: float
    opened_at: datetime
    opened_this_bar: bool = False
    accrued_swap_cost: float = 0.0
    # Latest local calendar date whose rollover instant has actually passed
    # while this position was open. Do not advance this before today's rollover.
    last_swap_date: date | None = None


@dataclass(frozen=True)
class _Quotes:
    bid_open: float
    bid_high: float
    bid_low: float
    bid_close: float
    ask_open: float
    ask_high: float
    ask_low: float
    ask_close: float


#: Entry-candle exit policy.  ``"conservative"`` is the shipped behaviour: no
#: take profit is ever credited in the candle that opened the position.  The
#: ``"legacy"`` value exists only so the controlled comparison script can replay
#: the pre-rewrite policy in the same process; configuration never sets it and
#: no production path assigns it.
ENTRY_CANDLE_POLICY = "conservative"


class PaperBroker:
    """Deterministic bar-level execution simulator."""

    def __init__(self, settings: Settings, *, spread: float | None = None) -> None:
        self.settings = settings
        costs = settings.costs
        self.spread = float(spread if spread is not None else (costs.spread_price or 0.0))
        if self.spread < 0:
            raise BrokerError("spread must not be negative")
        self.slippage = costs.slippage_price or 0.0
        self.commission_per_lot = costs.commission_per_lot or 0.0
        self.commission_minimum = costs.commission_minimum_per_order
        self.balance = settings.account.initial_balance
        self._pending: dict[str, PendingOrder] = {}
        self._positions: dict[str, _PaperPosition] = {}
        # Every order id this broker has ever accepted, so a later cancel can
        # tell "already terminal" apart from "never known" without exposing
        # internal containers to callers.
        self._known_orders: set[str] = set()
        self.closed_trades: list[ClosedTrade] = []
        self.ambiguous_executions = 0
        self.ambiguous_details: list[dict[str, object]] = []
        self.exits_by_reason: Counter[str] = Counter()
        self.fills = 0
        self.cancellations = 0
        self.gap_fills = 0
        # Entry-candle exit policy.  ``conservative`` is the shipped behaviour;
        # ``legacy`` exists only so the controlled comparison script can replay
        # the pre-rewrite policy in the same process.  Configuration never sets
        # it - see ENTRY_CANDLE_POLICY above.
        self.entry_candle_policy = ENTRY_CANDLE_POLICY
        # Conservative entry-candle accounting (see _exit_positions).
        self.entry_candle_sl_exits = 0
        self.entry_candle_tp_ignored = 0
        self.entry_candle_deferred = 0
        # Quote type actually observed in this run ("single" or "bidask").
        self._data_kind: str | None = None
        self._series = settings.backtest.input_price_series

    # -- quote reconstruction --------------------------------------------
    def _bid(self, raw: float) -> float:
        if self._series == "bid":
            return raw
        if self._series == "ask":
            return raw - self.spread
        return raw - self.spread / 2.0

    def _ask(self, raw: float) -> float:
        if self._series == "ask":
            return raw
        if self._series == "bid":
            return raw + self.spread
        return raw + self.spread / 2.0

    def _quotes(self, candle: Candle | BidAskCandle) -> _Quotes:
        if isinstance(candle, BidAskCandle):
            return _Quotes(
                bid_open=candle.bid_open,
                bid_high=candle.bid_high,
                bid_low=candle.bid_low,
                bid_close=candle.bid_close,
                ask_open=candle.ask_open,
                ask_high=candle.ask_high,
                ask_low=candle.ask_low,
                ask_close=candle.ask_close,
            )
        return _Quotes(
            bid_open=self._bid(candle.open),
            bid_high=self._bid(candle.high),
            bid_low=self._bid(candle.low),
            bid_close=self._bid(candle.close),
            ask_open=self._ask(candle.open),
            ask_high=self._ask(candle.high),
            ask_low=self._ask(candle.low),
            ask_close=self._ask(candle.close),
        )

    # -- queries ---------------------------------------------------------
    def pending_orders(self) -> tuple[PendingOrder, ...]:
        return tuple(self._pending.values())

    def is_pending(self, order_id: str) -> bool:
        """Public, non-invasive check that an order is still live."""
        return order_id in self._pending

    def open_positions(self) -> tuple[OpenPosition, ...]:
        return tuple(
            OpenPosition(
                ticket=position.ticket,
                order_id=position.order.order_id,
                candidate_key=position.order.candidate_key,
                side=position.order.side,
                entry_price=position.entry_price,
                stop_loss=position.order.stop_loss,
                take_profit=position.order.take_profit,
                lot_size=position.order.lot_size,
                opened_at=position.opened_at.isoformat(sep=" "),
            )
            for position in self._positions.values()
        )

    def size(self) -> int:
        return len(self._positions)

    def equity(self, candle: Candle) -> float:
        """Balance plus floating P/L at the bar's close."""
        quotes = self._quotes(candle)
        total = self.balance
        ounces = self.settings.account.contract_size
        for position in self._positions.values():
            order = position.order
            side = Side(order.side)
            mark = quotes.bid_close if side is Side.BUY else quotes.ask_close
            total += (mark - position.entry_price) * side.sign * order.lot_size * ounces
            total -= position.accrued_swap_cost
        return total

    # -- commands --------------------------------------------------------
    def place_limit_order(self, order: PendingOrder) -> str:
        if order.order_id in self._pending:
            raise BrokerError(f"order already pending: {order.order_id}")
        if any(
            position.order.order_id == order.order_id
            for position in self._positions.values()
        ):
            raise BrokerError(f"order already filled: {order.order_id}")
        self._pending[order.order_id] = order
        self._known_orders.add(order.order_id)
        return order.order_id

    def cancel_order(self, ticket: str) -> CancelOutcome:
        """Cancel a pending order and report what actually happened.

        A filled or already-cancelled order is ``ALREADY_TERMINAL`` and is not
        a failure; an order the broker has never seen is ``UNKNOWN``.
        """
        if self._pending.pop(ticket, None) is not None:
            self.cancellations += 1
            return CancelOutcome.CANCELLED
        if ticket in self._known_orders or ticket in self._positions:
            return CancelOutcome.ALREADY_TERMINAL
        return CancelOutcome.UNKNOWN

    def close_position(
        self,
        ticket: str,
        price: float,
        when: datetime,
        reason: str,
        candle: Candle | BidAskCandle | None = None,
        *,
        price_basis: ExitPriceBasis = ExitPriceBasis.CLOSE,
        open_quotes: tuple[float, float] | None = None,
    ) -> ClosedTrade | None:
        """Close a position at an explicitly chosen quote of the closing bar.

        ``open_quotes`` carries the ``(bid_open, ask_open)`` pair of the bar that
        is *currently forming* - the situation a level refresh creates at time T,
        when the open is known but the completed candle is not.  It is used
        instead of ``candle`` and, being a real Bid/Ask quote, never charges the
        configured spread a second time.

        ``price_basis`` says which quote of ``candle`` is used and is never
        inferred from ``reason``: a cycle refresh passes ``OPEN`` because the
        exit happens at the bar's open, while the end-of-data flatten keeps the
        default ``CLOSE``. With a BidAsk candle the real quote is used (BUY ->
        bid, SELL -> ask) and the configured spread is never added on top. A
        position opened from BidAsk data must therefore be closed with its bar:
        without one, the legacy fixed-spread reconstruction would charge the
        spread a second time, so that close is rejected instead.
        """
        position = self._positions.get(ticket)
        if position is None:
            return None
        side = Side(position.order.side)
        basis = ExitPriceBasis(price_basis)
        if open_quotes is not None:
            bid_open, ask_open = open_quotes
            quote = bid_open if side is Side.BUY else ask_open
            return self._close(ticket, quote, when, reason, real_quote=True)
        if isinstance(candle, BidAskCandle):
            if basis is ExitPriceBasis.OPEN:
                quote = candle.bid_open if side is Side.BUY else candle.ask_open
            else:
                quote = candle.bid_close if side is Side.BUY else candle.ask_close
        elif self._data_kind == "bidask":
            raise BrokerError(
                "BidAsk history cannot be closed without the bar's Bid/Ask quotes: "
                "the legacy fixed-spread fallback would charge the spread a second "
                "time. Pass candle=<BidAskCandle> so the real quote is used."
            )
        else:
            quote = self._bid(price) if side is Side.BUY else self._ask(price)
        return self._close(ticket, quote, when, reason, candle=candle)

    def close_all(
        self,
        price: float,
        when: datetime,
        reason: str,
        tickets: Sequence[str] | None = None,
        candle: Candle | BidAskCandle | None = None,
        *,
        price_basis: ExitPriceBasis = ExitPriceBasis.CLOSE,
    ) -> list[ClosedTrade]:
        targets = list(tickets) if tickets is not None else list(self._positions)
        closed: list[ClosedTrade] = []
        for ticket in targets:
            trade = self.close_position(
                ticket, price, when, reason, candle=candle, price_basis=price_basis
            )
            if trade is not None:
                closed.append(trade)
        return closed

    # -- simulation ------------------------------------------------------
    def process_bar(
        self,
        candle: Candle | BidAskCandle,
        *,
        fill_observer: Callable[[Fill, PendingOrder], None] | None = None,
    ) -> BarEvents:
        kind = "bidask" if isinstance(candle, BidAskCandle) else "single"
        if self._data_kind is None:
            self._data_kind = kind
        elif self._data_kind != kind:
            raise BrokerError(
                "mixed Candle and BidAskCandle input is not supported in one run: "
                f"the run started with {self._data_kind} quotes and received a "
                f"{kind} candle at {candle.open_time}; use one quote type per data set"
            )
        quotes = self._quotes(candle)
        # A position opened on an earlier bar is no longer "fresh" and may gap
        # at this bar's open. This must be cleared *before* the first pass.
        for position in self._positions.values():
            position.opened_this_bar = False
        exits = self._exit_positions(candle, quotes, include_fresh=False)
        fills = self._fill_pending(candle, quotes, fill_observer=fill_observer)
        exits.extend(self._exit_positions(candle, quotes, include_fresh=True))
        return BarEvents(fills=fills, exits=exits)

    def accrue_swap(self, when: datetime) -> float:
        """Accrue configured hypothetical swap at every crossed rollover.

        The timestamp is the current bar OPEN in UTC. Missed rollover instants
        across weekend/session gaps are processed chronologically, but only on
        configured rollover weekdays. A position is charged only if it existed
        before the relevant rollover instant.
        """
        execution = self.settings.execution
        timezone_name = execution.rollover_timezone or execution.broker_server_timezone
        rollover_text = execution.rollover_time or execution.broker_server_close_time
        if not timezone_name or not rollover_text or not self._positions:
            return 0.0
        zone = ZoneInfo(timezone_name)
        moment = when.replace(tzinfo=timezone.utc) if when.tzinfo is None else when.astimezone(timezone.utc)
        local_now = moment.astimezone(zone)
        hour, minute = (int(part) for part in rollover_text.split(":"))
        rollover_clock = time(hour, minute)
        rollover_days = execution.rollover_days
        added = 0.0
        for position in self._positions.values():
            opened_utc = (
                position.opened_at.replace(tzinfo=timezone.utc)
                if position.opened_at.tzinfo is None
                else position.opened_at.astimezone(timezone.utc)
            )
            opened_local = opened_utc.astimezone(zone)

            # Only mark a local date processed after its rollover instant has
            # passed. The previous implementation advanced this date on every
            # bar, including 16:45 before a 17:00 rollover, which could skip
            # that night's charge permanently.
            today_rollover = datetime.combine(local_now.date(), rollover_clock, tzinfo=zone)
            last_complete_day = (
                local_now.date()
                if local_now >= today_rollover
                else local_now.date() - timedelta(days=1)
            )
            first_day = (
                position.last_swap_date + timedelta(days=1)
                if position.last_swap_date is not None
                else opened_local.date()
            )
            day = first_day
            while day <= last_complete_day:
                rollover_local = datetime.combine(day, rollover_clock, tzinfo=zone)
                if (
                    day.weekday() in rollover_days
                    and opened_local < rollover_local
                    and rollover_local <= local_now
                ):
                    if position.order.side == Side.BUY.value:
                        rate = self.settings.costs.swap_long_per_lot_per_night
                    else:
                        rate = self.settings.costs.swap_short_per_lot_per_night
                    if rate is None:
                        rate = self.settings.costs.swap_per_lot_per_night
                    if rate is not None:
                        multiplier = (
                            execution.triple_swap_multiplier
                            if day.weekday() == execution.triple_swap_weekday
                            else 1.0
                        )
                        charge = float(rate) * position.order.lot_size * multiplier
                        position.accrued_swap_cost += charge
                        added += charge
                day += timedelta(days=1)
            if last_complete_day >= first_day:
                position.last_swap_date = last_complete_day
        return added

    # -- internals -------------------------------------------------------
    def _ounces(self, lot_size: float) -> float:
        return lot_size * self.settings.account.contract_size

    def _close(
        self,
        ticket: str,
        intended_quote: float,
        when: datetime,
        reason: str,
        candle: Candle | BidAskCandle | None = None,
        ambiguous: bool = False,
        *,
        real_quote: bool | None = None,
        entry_candle: bool = False,
    ) -> ClosedTrade | None:
        """Close the position and record the resulting trade."""
        position = self._positions.pop(ticket, None)
        if position is None:
            return None
        order = position.order
        side = Side(order.side)
        ounces = self._ounces(order.lot_size)
        decimals = self.settings.price_decimals
        slip = self.slippage if reason in _MARKET_EXITS else 0.0
        # Slippage is always adverse: lower for a long exit, higher for a short.
        actual = intended_quote - slip if side is Side.BUY else intended_quote + slip
        actual = round(actual, decimals)

        realized_intended = (
            (intended_quote - position.entry_price) * side.sign * ounces
        )

        real_mode = (
            real_quote
            if real_quote is not None
            else (candle is not None and isinstance(candle, BidAskCandle))
        )
        spread_cost = 0.0 if real_mode else self.spread * ounces
        slippage_cost = slip * ounces
        commission = self.commission_per_lot * order.lot_size
        if self.commission_minimum is not None:
            # One closed trade is one order round trip, so a per-order minimum
            # is a floor on this trade's round-turn commission.
            commission = max(commission, self.commission_minimum)
        swap_cost = position.accrued_swap_cost

        gross = realized_intended + spread_cost
        costs = spread_cost + commission + slippage_cost + swap_cost
        net = gross - costs

        trade = ClosedTrade(
            order_id=order.order_id,
            ticket=ticket,
            kind=order.kind,
            candidate_key=order.candidate_key,
            side=order.side,
            lot_size=order.lot_size,
            entry_price=position.entry_price,
            stop_loss=order.stop_loss,
            take_profit=order.take_profit,
            entry_time=position.opened_at,
            exit_time=when,
            exit_price=actual,
            exit_reason=reason,
            gross_pnl=gross,
            costs=costs,
            net_pnl=net,
            spread_cost=spread_cost,
            commission=commission,
            slippage_cost=slippage_cost,
            swap_cost=swap_cost,
            ambiguous=ambiguous,
            reference_price=order.reference_price,
            cycle_id=order.cycle_id,
            monthly_level_id=order.monthly_level_id,
            weekly_level_id=order.weekly_level_id,
            entry_candle_exit=entry_candle,
        )
        self.balance += net
        self.closed_trades.append(trade)
        self.exits_by_reason[reason] += 1
        return trade

    def _mark_ambiguous(self, position: _PaperPosition, candle: Candle, reason: str) -> None:
        self.ambiguous_executions += 1
        self.ambiguous_details.append(
            {
                "order_id": position.order.order_id,
                "time": candle.open_time.isoformat(sep=" "),
                "reason": reason,
                "policy": self.settings.backtest.same_bar_policy,
                "bar": {
                    "open": candle.open,
                    "high": candle.high,
                    "low": candle.low,
                    "close": candle.close,
                },
            }
        )

    def _exit_positions(
        self, candle: Candle, quotes: _Quotes, *, include_fresh: bool
    ) -> list[ClosedTrade]:
        closed: list[ClosedTrade] = []
        for ticket in list(self._positions):
            position = self._positions.get(ticket)
            if position is None:
                continue
            if position.opened_this_bar and not include_fresh:
                continue
            if not position.opened_this_bar and include_fresh:
                continue
            use_open = not position.opened_this_bar
            order = position.order
            side = Side(order.side)

            if side is Side.BUY:
                open_ref = quotes.bid_open
                high_ref = quotes.bid_high
                low_ref = quotes.bid_low
                stop_hit = lambda: low_ref <= order.stop_loss  # noqa: E731
                target_hit = lambda: high_ref >= order.take_profit  # noqa: E731
            else:
                open_ref = quotes.ask_open
                high_ref = quotes.ask_high
                low_ref = quotes.ask_low
                stop_hit = lambda: high_ref >= order.stop_loss  # noqa: E731
                target_hit = lambda: low_ref <= order.take_profit  # noqa: E731

            if position.opened_this_bar and self.entry_candle_policy == "conservative":
                # Conservative entry-candle policy.  M15 OHLC cannot prove the
                # order of prices inside one bar, so a take profit touched in
                # the candle that opened the position is never credited - it
                # may have happened before the fill.  An adverse stop is assumed
                # to happen after the fill, which can only worsen the outcome.
                intrabar_stop = stop_hit()
                intrabar_target = target_hit()
                if intrabar_stop:
                    double_touch = intrabar_target
                    if double_touch:
                        self._mark_ambiguous(position, candle, EXIT_STOP_LOSS)
                    trade = self._close(
                        ticket,
                        order.stop_loss,
                        candle.open_time,
                        EXIT_STOP_LOSS,
                        candle=candle,
                        ambiguous=double_touch,
                        entry_candle=True,
                    )
                    if trade is not None:
                        self.entry_candle_sl_exits += 1
                        closed.append(trade)
                    continue
                if intrabar_target:
                    self.entry_candle_tp_ignored += 1
                self.entry_candle_deferred += 1
                continue

            reason: str | None = None
            price = 0.0
            gapped = False

            if use_open:
                gap_stop = (
                    open_ref <= order.stop_loss
                    if side is Side.BUY
                    else open_ref >= order.stop_loss
                )
                gap_target = (
                    open_ref >= order.take_profit
                    if side is Side.BUY
                    else open_ref <= order.take_profit
                )
                if gap_stop:
                    reason, price = EXIT_STOP_LOSS, open_ref
                    gapped = True
                elif gap_target:
                    reason, price = EXIT_TAKE_PROFIT, open_ref
                    gapped = True

            intrabar_stop = stop_hit()
            intrabar_target = target_hit()

            if reason is None:
                if intrabar_stop and intrabar_target:
                    reason, price = EXIT_STOP_LOSS, order.stop_loss
                elif intrabar_stop:
                    reason, price = EXIT_STOP_LOSS, order.stop_loss
                elif intrabar_target:
                    reason, price = EXIT_TAKE_PROFIT, order.take_profit

            if reason is None:
                continue

            # Ambiguous means exactly one thing: this bar's own range touched
            # both brackets, so their order is unknown and stop_first decides.
            # That holds whether the position was opened on this bar or an
            # earlier one. An exit already fixed by the bar's open is not
            # ambiguous, and the event is counted at most once per trade.
            double_touch = intrabar_stop and intrabar_target and not gapped
            if double_touch:
                self._mark_ambiguous(position, candle, EXIT_STOP_LOSS)
            trade = self._close(
                ticket, price, candle.open_time, reason, candle=candle,
                ambiguous=double_touch,
            )
            if trade is not None:
                closed.append(trade)

        return closed

    def _fill_pending(
        self,
        candle: Candle,
        quotes: _Quotes,
        *,
        fill_observer: Callable[[Fill, PendingOrder], None] | None = None,
    ) -> list[Fill]:
        fills: list[Fill] = []
        decimals = self.settings.price_decimals
        max_open = self.settings.orders.max_open_positions
        # Deterministic order: sort pending order ids so fill eligibility does
        # not depend on dict insertion order.
        for order_id in sorted(self._pending):
            if order_id not in self._pending:
                continue
            if len(self._positions) >= max_open:
                break
            order = self._pending[order_id]
            side = Side(order.side)
            # Only a strict pass through the limit is a gap; opening exactly at
            # the limit is a normal fill at the limit.
            if side is Side.BUY:
                if quotes.ask_low > order.entry_price:
                    continue
                gap = quotes.ask_open < order.entry_price
                fill_price = quotes.ask_open if gap else order.entry_price
            else:
                if quotes.bid_high < order.entry_price:
                    continue
                gap = quotes.bid_open > order.entry_price
                fill_price = quotes.bid_open if gap else order.entry_price

            fill_price = round(fill_price, decimals)
            del self._pending[order_id]
            self._positions[order_id] = _PaperPosition(
                ticket=order_id,
                order=order,
                entry_price=fill_price,
                opened_at=candle.open_time,
                opened_this_bar=True,
            )
            self.fills += 1
            if gap:
                self._charge_gap_fill()
            fill = Fill(
                order_id=order.order_id,
                ticket=order_id,
                side=order.side,
                price=fill_price,
                time=candle.open_time,
                lot_size=order.lot_size,
                requested_price=order.entry_price,
                gap=gap,
            )
            fills.append(fill)
            if fill_observer is not None:
                fill_observer(fill, order)
        return fills

    def _charge_gap_fill(self) -> None:
        self.gap_fills += 1


class MT5Broker:  # pragma: no cover - requires a live, verified terminal
    """Minimal MetaTrader 5 adapter, disabled unless explicitly enabled.

    Present only so the interface is complete. It is explicitly out of scope for
    the current development phase and is never exercised by the test suite.
    """

    def __init__(self, settings: Settings) -> None:
        if settings.execution.mode != "live" or not settings.execution.live_trading_enabled:
            raise BrokerError(
                "live trading is disabled; set execution.mode: live and "
                "LIVE_TRADING_ENABLED=true only after verification"
            )
        login = os.environ.get("MT5_LOGIN")
        password = os.environ.get("MT5_PASSWORD")
        server = os.environ.get("MT5_SERVER")
        if not (login and password and server):
            raise BrokerError("MT5_LOGIN, MT5_PASSWORD and MT5_SERVER are required")

        try:
            import MetaTrader5 as mt5  # type: ignore[import-not-found]
        except ModuleNotFoundError as exc:
            raise BrokerError(
                "MetaTrader5 package is not installed in this environment"
            ) from exc

        self._mt5 = mt5
        self.settings = settings
        kwargs = {"login": int(login), "password": password, "server": server}
        path = settings.execution.mt5.path or os.environ.get("MT5_PATH")
        if path:
            kwargs["path"] = path
        if not mt5.initialize(**kwargs):
            raise BrokerError(f"MT5 initialize failed: {mt5.last_error()}")

        self.symbol = settings.execution.mt5.symbol
        if not mt5.symbol_select(self.symbol, True):
            raise BrokerError(f"MT5 could not select {self.symbol}")
        info = mt5.symbol_info(self.symbol)
        if info is None:
            raise BrokerError(f"MT5 symbol_info unavailable for {self.symbol}")
        if float(info.trade_contract_size) != settings.account.contract_size:
            raise BrokerError(
                "contract size mismatch: broker reports "
                f"{info.trade_contract_size}, config assumes "
                f"{settings.account.contract_size}; update configuration "
                "only after verifying the symbol specification"
            )
        self._digits = int(info.digits)
        if self._digits != settings.price_decimals:
            raise BrokerError(
                f"price digits mismatch: broker {self._digits}, config "
                f"{settings.price_decimals}"
            )

    def _filling_mode(self) -> int:
        info = self._mt5.symbol_info(self.symbol)
        supported = int(info.filling_mode)
        if supported & 2:  # SYMBOL_FILLING_IOC
            return self._mt5.ORDER_FILLING_IOC
        if supported & 1:  # SYMBOL_FILLING_FOK
            return self._mt5.ORDER_FILLING_FOK
        return self._mt5.ORDER_FILLING_RETURN

    def place_limit_order(self, order: PendingOrder) -> str:
        mt5 = self._mt5
        side = Side(order.side)
        request = {
            "action": mt5.TRADE_ACTION_PENDING,
            "symbol": self.symbol,
            "volume": order.lot_size,
            "type": (
                mt5.ORDER_TYPE_BUY_LIMIT
                if side is Side.BUY
                else mt5.ORDER_TYPE_SELL_LIMIT
            ),
            "price": order.entry_price,
            "sl": order.stop_loss,
            "tp": order.take_profit,
            "deviation": 0,
            "magic": self.settings.execution.mt5.magic,
            "type_time": mt5.ORDER_TIME_GTC,
            "type_filling": self._filling_mode(),
            "comment": order.order_id[:31],
        }
        result = mt5.order_send(request)
        if result is None or result.retcode != mt5.TRADE_RETCODE_DONE:
            raise BrokerError(f"MT5 order_send failed: {getattr(result, 'retcode', None)}")
        return str(result.order)

    def cancel_order(self, ticket: str) -> CancelOutcome:
        mt5 = self._mt5
        result = mt5.order_send(
            {"action": mt5.TRADE_ACTION_REMOVE, "order": int(ticket)}
        )
        if result is None or result.retcode != mt5.TRADE_RETCODE_DONE:
            raise BrokerError(f"MT5 cancel failed for {ticket}")
        return CancelOutcome.CANCELLED

    def close_position(
        self, ticket: str, price: float, when: datetime, reason: str
    ) -> ClosedTrade | None:
        raise BrokerError(
            "live position closing is not implemented in V1; reconcile manually "
            "through the terminal"
        )

    def pending_orders(self) -> tuple[PendingOrder, ...]:
        raise BrokerError("live order reconciliation is not implemented in V1")

    def open_positions(self) -> tuple[OpenPosition, ...]:
        raise BrokerError("live position reconciliation is not implemented in V1")


def build_broker(settings: Settings) -> Broker:
    if settings.execution.mode == "simulation":
        return PaperBroker(settings)
    if settings.execution.mode == "live":
        return MT5Broker(settings)
    raise BrokerError(f"unknown execution mode: {settings.execution.mode}")
