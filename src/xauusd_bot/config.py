"""Configuration loading and validation.

Unresolved *policy* values stay ``None``. Nothing here supplies a fallback for a
value the strategy owner has not approved. The only unresolved V1 strategy
parameter is ``strategy.confluence_tolerance_pips``; First-Touch selection and
zone-wide directional credit consumption are automatic confirmed rules.

Everything else in the order rules is confirmed (see README "Confirmed rules"),
so it is validated rather than left open:

* order direction is derived from the current market price (levels above the
  market produce SELL limits, levels below produce BUY limits),
* a refresh always closes open positions (``close_all`` only; ``keep_open`` is
  explicitly not implemented).
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field, replace
from datetime import datetime
from pathlib import Path
from typing import Any

import yaml
from dotenv import load_dotenv

ALLOWED_REFERENCE_MODES = ("monthly", "weekly", "midpoint")
ALLOWED_OWNERSHIP_MODES = ("monthly", "weekly", "both")
# ``keep_open`` is deliberately not implemented: refresh closes every position.
ALLOWED_REFRESH_POLICIES = ("close_all",)
ALLOWED_ORDER_SIDES = ("BUY", "SELL")
ALLOWED_EXECUTION_MODES = ("simulation", "live")
ALLOWED_SAME_BAR_POLICIES = ("stop_first",)
ALLOWED_PRICE_SERIES = ("bid", "ask", "mid")


class ConfigError(ValueError):
    """Raised when configuration is missing, malformed or contradictory."""


def _section(raw: dict[str, Any], name: str) -> dict[str, Any]:
    value = raw.get(name) or {}
    if not isinstance(value, dict):
        raise ConfigError(f"config section '{name}' must be a mapping")
    return value


def _number(value: Any, name: str) -> float:
    try:
        return float(value)
    except (TypeError, ValueError) as exc:
        raise ConfigError(f"{name} must be a number, got {value!r}") from exc


def _optional_number(value: Any, name: str) -> float | None:
    if value is None or value == "":
        return None
    number = _number(value, name)
    if number < 0:
        raise ConfigError(f"{name} must not be negative")
    return number


def _optional_text(value: Any, name: str) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


@dataclass(frozen=True)
class DataSettings:
    # Execution feed only.  It is never used to calculate Monthly or Weekly
    # reference levels when the native period files are configured.
    base_csv: str = "data/XAUUSD_15m.csv"
    base_timeframe: str = "M15"
    monthly_levels_csv: str | None = None
    weekly_levels_csv: str | None = None
    # Disabled in the shipped production config. This opt-in exists only for
    # legacy/in-memory tests and explicitly old library clients; it must never
    # silently substitute M15 aggregation for the native 1M/1W source files.
    legacy_period_aggregation_enabled: bool = False
    # Canonical timestamps in the CSV files and inside the engine remain UTC.
    # This timezone is only used for user-facing dates/times.
    display_timezone: str = "Asia/Tehran"


@dataclass(frozen=True)
class AccountSettings:
    initial_balance: float = 10_000.0
    contract_size: float = 100.0
    currency: str = "USD"
    leverage: float | None = None


@dataclass(frozen=True)
class OrderSettings:
    lot_size: float = 0.01
    buy_offset_price: float = 0.50
    sell_offset_price: float = 0.50
    stop_loss_pips: float = 60.0
    take_profit_pips: float = 60.0
    max_pending_orders: int = 4
    max_open_positions: int = 2


@dataclass(frozen=True)
class StrategySettings:
    confluence_tolerance_pips: float | None = None
    confluence_entry_reference: str | None = None
    line_credit_ownership: str | None = None
    # None means "no extra restriction": direction follows the market rule and
    # both sides are permitted. A tuple restricts which sides may be planned.
    order_sides: tuple[str, ...] | None = None
    refresh_position_policy: str | None = "close_all"

    def missing(self) -> tuple[str, ...]:
        names: list[str] = []
        if self.confluence_tolerance_pips is None:
            names.append("strategy.confluence_tolerance_pips")
        # confluence_entry_reference and line_credit_ownership are now automatic;
        # they are no longer required settings.
        return tuple(names)


@dataclass(frozen=True)
class MT5Settings:
    symbol: str = "XAUUSD"
    path: str | None = None
    magic: int = 0


@dataclass(frozen=True)
class ExecutionSettings:
    mode: str = "simulation"
    live_trading_enabled: bool = False
    eod_close_enabled: bool = False
    broker_server_timezone: str | None = None
    broker_server_close_time: str | None = None
    eod_close_buffer_minutes: int = 15
    eod_close_days: tuple[int, ...] = (0, 1, 2, 3, 4)
    cancel_pending_at_eod: bool = True
    # Session calendar and EOD quote policy. The calendar is an external
    # simulation input (holidays, early closes, reopen clock); it is never
    # derived from prices. max_quote_age_seconds == 0 demands a quote at the
    # exact flatten deadline.
    eod_session_open_time: str | None = None
    eod_max_quote_age_seconds: float = 0.0
    session_calendar: dict[str, object] | None = None
    rollover_time: str | None = None
    rollover_timezone: str | None = None
    rollover_days: tuple[int, ...] = (0, 1, 2, 3, 4)
    triple_swap_weekday: int = 2
    triple_swap_multiplier: float = 3.0
    mt5: MT5Settings = field(default_factory=MT5Settings)


@dataclass(frozen=True)
class CostSettings:
    spread_price: float | None = None
    commission_per_lot: float | None = None  # round-turn total per 1.00 lot
    slippage_price: float | None = None
    swap_per_lot_per_night: float | None = None  # legacy symmetric fallback
    swap_long_per_lot_per_night: float | None = None
    swap_short_per_lot_per_night: float | None = None
    #: Optional USD floor applied to one closed trade's round-turn commission
    #: (one closed trade == one order round trip). ``None`` = no floor.
    commission_minimum_per_order: float | None = None

    def modelled(self) -> dict[str, bool]:
        return {
            "spread": self.spread_price is not None,
            "commission": self.commission_per_lot is not None,
            "slippage": self.slippage_price is not None,
            "swap": (
                self.swap_per_lot_per_night is not None
                or (self.swap_long_per_lot_per_night is not None
                    and self.swap_short_per_lot_per_night is not None)
            ),
        }

    def complete(self) -> bool:
        return all(self.modelled().values())


@dataclass(frozen=True)
class BacktestSettings:
    """Historical evaluation protocol. Dates are inclusive ISO dates."""

    development_start: str = "2005-01-01"
    development_end: str = "2014-12-31"
    validation_start: str = "2015-01-01"
    validation_end: str = "2019-12-31"
    out_of_sample_start: str = "2020-01-01"
    out_of_sample_end: str = "2026-01-30"
    # Documented conservative rule for a bar that contains both bracket levels.
    same_bar_policy: str = "stop_first"
    # Which quote the single CSV price series represents.
    input_price_series: str = "bid"
    # The overnight-flat rule cannot be simulated until the broker server
    # timezone and the session close schedule are established.
    overnight_rule: str = "disabled"
    overnight_rule_reason: str = (
        "broker server timezone and market close schedule are not established"
    )

    def periods(self) -> dict[str, tuple[str, str]]:
        return {
            "development": (self.development_start, self.development_end),
            "validation": (self.validation_start, self.validation_end),
            "out_of_sample": (self.out_of_sample_start, self.out_of_sample_end),
        }

    def bounds(
        self, name: str, display_timezone: str = "UTC"
    ) -> tuple[datetime, datetime]:
        start, end = self.periods()[name]
        from .time_utils import parse_user_datetime
        return (
            parse_user_datetime(start, display_timezone),
            parse_user_datetime(end, display_timezone, end_of_day=True),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "development": [self.development_start, self.development_end],
            "validation": [self.validation_start, self.validation_end],
            "out_of_sample": [self.out_of_sample_start, self.out_of_sample_end],
            "same_bar_policy": self.same_bar_policy,
            "input_price_series": self.input_price_series,
            "overnight_rule": self.overnight_rule,
            "overnight_rule_reason": self.overnight_rule_reason,
        }


@dataclass(frozen=True)
class Settings:
    instrument: str = "XAUUSD"
    price_decimals: int = 2
    data: DataSettings = field(default_factory=DataSettings)
    account: AccountSettings = field(default_factory=AccountSettings)
    orders: OrderSettings = field(default_factory=OrderSettings)
    strategy: StrategySettings = field(default_factory=StrategySettings)
    execution: ExecutionSettings = field(default_factory=ExecutionSettings)
    costs: CostSettings = field(default_factory=CostSettings)
    backtest: BacktestSettings = field(default_factory=BacktestSettings)
    project_root: str = "."

    # -- helpers ---------------------------------------------------------
    def data_path(self) -> Path:
        path = Path(self.data.base_csv)
        return path if path.is_absolute() else Path(self.project_root) / path

    def monthly_levels_path(self) -> Path | None:
        value = self.data.monthly_levels_csv
        if not value:
            return None
        path = Path(value)
        return path if path.is_absolute() else Path(self.project_root) / path

    def weekly_levels_path(self) -> Path | None:
        value = self.data.weekly_levels_csv
        if not value:
            return None
        path = Path(value)
        return path if path.is_absolute() else Path(self.project_root) / path

    def missing_settings(self) -> tuple[str, ...]:
        return self.strategy.missing()

    def deprecation_warnings(self) -> tuple[str, ...]:
        """Legacy fields that are accepted for compatibility but never used.

        Entry-line selection is automatic First-Touch and credit consumption is
        zone-wide for the filled direction, so a stored reference/ownership
        value cannot change execution.  Supplying one is surfaced instead of
        silently ignored, because it used to be a real strategy axis.
        """
        notes: list[str] = []
        if self.strategy.confluence_entry_reference is not None:
            notes.append(
                "DEPRECATED strategy.confluence_entry_reference="
                f"{self.strategy.confluence_entry_reference!r} is ignored: entry "
                "selection is automatic First-Touch (BUY highest eligible line, "
                "SELL lowest eligible line). Remove it from the configuration."
            )
        if self.strategy.line_credit_ownership is not None:
            notes.append(
                "DEPRECATED strategy.line_credit_ownership="
                f"{self.strategy.line_credit_ownership!r} is ignored: a confluence "
                "fill consumes both member lines' credits for the filled direction."
            )
        return tuple(notes)

    def live_guard_reasons(self) -> tuple[str, ...]:
        """Conditions that must all hold before any live order is allowed."""
        reasons: list[str] = []
        if self.execution.mode != "live":
            reasons.append("execution.mode is not 'live'")
        if not self.execution.live_trading_enabled:
            reasons.append("LIVE_TRADING_ENABLED is not true")
        return tuple(reasons)

    def to_dict(self) -> dict[str, Any]:
        return {
            "instrument": self.instrument,
            "price_decimals": self.price_decimals,
            "data": {
                "base_csv": self.data.base_csv,
                "base_timeframe": self.data.base_timeframe,
                "monthly_levels_csv": self.data.monthly_levels_csv,
                "weekly_levels_csv": self.data.weekly_levels_csv,
                "legacy_period_aggregation_enabled": self.data.legacy_period_aggregation_enabled,
                "display_timezone": self.data.display_timezone,
                "execution_feed_role": "execution_only_not_used_for_period_levels",
            },
            "account": {
                "initial_balance": self.account.initial_balance,
                "contract_size": self.account.contract_size,
                "currency": self.account.currency,
                "leverage": self.account.leverage,
            },
            "orders": {
                "lot_size": self.orders.lot_size,
                "buy_offset_price": self.orders.buy_offset_price,
                "sell_offset_price": self.orders.sell_offset_price,
                "stop_loss_pips": self.orders.stop_loss_pips,
                "take_profit_pips": self.orders.take_profit_pips,
                "max_pending_orders": self.orders.max_pending_orders,
                "max_open_positions": self.orders.max_open_positions,
            },
            "strategy": {
                "confluence_tolerance_pips": self.strategy.confluence_tolerance_pips,
                "confluence_entry_reference": self.strategy.confluence_entry_reference,
                "line_credit_ownership": self.strategy.line_credit_ownership,
                "order_sides": (
                    list(self.strategy.order_sides)
                    if self.strategy.order_sides is not None
                    else None
                ),
                "refresh_position_policy": self.strategy.refresh_position_policy,
            },
            "execution": {
                "mode": self.execution.mode,
                "live_trading_enabled": self.execution.live_trading_enabled,
                "eod_close_enabled": self.execution.eod_close_enabled,
                "broker_server_timezone": self.execution.broker_server_timezone,
                "broker_server_close_time": self.execution.broker_server_close_time,
                "eod_close_buffer_minutes": self.execution.eod_close_buffer_minutes,
                "eod_close_days": list(self.execution.eod_close_days),
                "cancel_pending_at_eod": self.execution.cancel_pending_at_eod,
                "eod_session_open_time": self.execution.eod_session_open_time,
                "eod_max_quote_age_seconds": self.execution.eod_max_quote_age_seconds,
                "session_calendar": self.execution.session_calendar,
                "rollover_time": self.execution.rollover_time,
                "rollover_timezone": self.execution.rollover_timezone,
                "rollover_days": list(self.execution.rollover_days),
                "triple_swap_weekday": self.execution.triple_swap_weekday,
                "triple_swap_multiplier": self.execution.triple_swap_multiplier,
                "mt5": {
                    "symbol": self.execution.mt5.symbol,
                    "path": self.execution.mt5.path,
                    "magic": self.execution.mt5.magic,
                },
            },
            "costs": {
                "spread_price": self.costs.spread_price,
                "commission_per_lot": self.costs.commission_per_lot,
                "slippage_price": self.costs.slippage_price,
                "swap_per_lot_per_night": self.costs.swap_per_lot_per_night,
                "swap_long_per_lot_per_night": self.costs.swap_long_per_lot_per_night,
                "swap_short_per_lot_per_night": self.costs.swap_short_per_lot_per_night,
                "commission_minimum_per_order": self.costs.commission_minimum_per_order,
                "modelled": self.costs.modelled(),
                "complete": self.costs.complete(),
            },
            "backtest": self.backtest.to_dict(),
        }

    def with_overrides(
        self,
        *,
        confluence_tolerance_pips: float | None = None,
        confluence_entry_reference: str | None = None,
        line_credit_ownership: str | None = None,
        order_sides: tuple[str, ...] | None = None,
        refresh_position_policy: str | None = None,
        costs: CostSettings | None = None,
    ) -> "Settings":
        """Explicit, caller-supplied policy values (never silent defaults)."""
        strategy = replace(
            self.strategy,
            confluence_tolerance_pips=(
                confluence_tolerance_pips
                if confluence_tolerance_pips is not None
                else self.strategy.confluence_tolerance_pips
            ),
            confluence_entry_reference=(
                confluence_entry_reference
                if confluence_entry_reference is not None
                else self.strategy.confluence_entry_reference
            ),
            line_credit_ownership=(
                line_credit_ownership
                if line_credit_ownership is not None
                else self.strategy.line_credit_ownership
            ),
            order_sides=(
                order_sides if order_sides is not None else self.strategy.order_sides
            ),
            refresh_position_policy=(
                refresh_position_policy
                if refresh_position_policy is not None
                else self.strategy.refresh_position_policy
            ),
        )
        return validate_settings(
            replace(self, strategy=strategy, costs=costs or self.costs)
        )


def _parse_strategy(raw: dict[str, Any]) -> StrategySettings:
    tolerance = _optional_number(
        raw.get("confluence_tolerance_pips"), "strategy.confluence_tolerance_pips"
    )
    reference = _optional_text(
        raw.get("confluence_entry_reference"), "strategy.confluence_entry_reference"
    )
    ownership = _optional_text(
        raw.get("line_credit_ownership"), "strategy.line_credit_ownership"
    )
    refresh = _optional_text(
        raw.get("refresh_position_policy"), "strategy.refresh_position_policy"
    )

    sides_value = raw.get("order_sides")
    sides: tuple[str, ...] | None
    if sides_value is None:
        sides = None
    else:
        if not isinstance(sides_value, (list, tuple)) or not sides_value:
            raise ConfigError("strategy.order_sides must be a non-empty list")
        normalized = tuple(str(side).strip().upper() for side in sides_value)
        if len(set(normalized)) != len(normalized):
            raise ConfigError("strategy.order_sides contains duplicates")
        sides = normalized

    return StrategySettings(
        confluence_tolerance_pips=tolerance,
        confluence_entry_reference=reference,
        line_credit_ownership=ownership,
        order_sides=sides,
        refresh_position_policy=refresh if refresh is not None else "close_all",
    )


def _parse_backtest(raw: dict[str, Any]) -> BacktestSettings:
    base = BacktestSettings()
    return BacktestSettings(
        development_start=str(raw.get("development_start", base.development_start)),
        development_end=str(raw.get("development_end", base.development_end)),
        validation_start=str(raw.get("validation_start", base.validation_start)),
        validation_end=str(raw.get("validation_end", base.validation_end)),
        out_of_sample_start=str(
            raw.get("out_of_sample_start", base.out_of_sample_start)
        ),
        out_of_sample_end=str(raw.get("out_of_sample_end", base.out_of_sample_end)),
        same_bar_policy=str(raw.get("same_bar_policy", base.same_bar_policy)),
        input_price_series=str(
            raw.get("input_price_series", base.input_price_series)
        ).lower(),
        overnight_rule=str(raw.get("overnight_rule", base.overnight_rule)),
        overnight_rule_reason=str(
            raw.get("overnight_rule_reason", base.overnight_rule_reason)
        ),
    )


def settings_from_dict(raw: dict[str, Any], project_root: str = ".") -> Settings:
    if not isinstance(raw, dict):
        raise ConfigError("config root must be a mapping")

    data = _section(raw, "data")
    account = _section(raw, "account")
    orders = _section(raw, "orders")
    execution = _section(raw, "execution")
    costs = _section(raw, "costs")
    mt5 = _section(execution, "mt5")

    settings = Settings(
        instrument=str(raw.get("instrument", "XAUUSD")).strip().upper(),
        price_decimals=int(raw.get("price_decimals", 2)),
        data=DataSettings(
            base_csv=str(data.get("base_csv", "data/XAUUSD_15m.csv")),
            base_timeframe=str(data.get("base_timeframe", "M15")),
            monthly_levels_csv=_optional_text(
                data.get("monthly_levels_csv"), "data.monthly_levels_csv"
            ),
            weekly_levels_csv=_optional_text(
                data.get("weekly_levels_csv"), "data.weekly_levels_csv"
            ),
            legacy_period_aggregation_enabled=bool(
                data.get("legacy_period_aggregation_enabled", False)
            ),
            display_timezone=str(data.get("display_timezone", "Asia/Tehran")),
        ),
        account=AccountSettings(
            initial_balance=_number(
                account.get("initial_balance", 10_000.0), "account.initial_balance"
            ),
            contract_size=_number(
                account.get("contract_size", 100.0), "account.contract_size"
            ),
            currency=str(account.get("currency", "USD")).upper(),
            leverage=(
                None if account.get("leverage") is None
                else _number(account.get("leverage"), "account.leverage")
            ),
        ),
        orders=OrderSettings(
            lot_size=_number(orders.get("lot_size", 0.01), "orders.lot_size"),
            buy_offset_price=_number(
                orders.get("buy_offset_price", 0.50), "orders.buy_offset_price"
            ),
            sell_offset_price=_number(
                orders.get("sell_offset_price", 0.50), "orders.sell_offset_price"
            ),
            stop_loss_pips=_number(
                orders.get("stop_loss_pips", 60.0), "orders.stop_loss_pips"
            ),
            take_profit_pips=_number(
                orders.get("take_profit_pips", 60.0), "orders.take_profit_pips"
            ),
            max_pending_orders=int(
                orders.get("max_pending_orders", 4)
            ),
            max_open_positions=int(orders.get("max_open_positions", 2)),
        ),
        strategy=_parse_strategy(_section(raw, "strategy")),
        execution=ExecutionSettings(
            mode=str(execution.get("mode", "simulation")).strip().lower(),
            live_trading_enabled=bool(execution.get("live_trading_enabled", False)),
            eod_close_enabled=bool(execution.get("eod_close_enabled", False)),
            broker_server_timezone=_optional_text(
                execution.get("broker_server_timezone"),
                "execution.broker_server_timezone",
            ),
            broker_server_close_time=_optional_text(
                execution.get("broker_server_close_time"),
                "execution.broker_server_close_time",
            ),
            eod_close_buffer_minutes=int(execution.get("eod_close_buffer_minutes", 15)),
            eod_close_days=tuple(int(day) for day in execution.get("eod_close_days", (0, 1, 2, 3, 4))),
            cancel_pending_at_eod=bool(execution.get("cancel_pending_at_eod", True)),
            eod_session_open_time=_optional_text(
                execution.get("eod_session_open_time"),
                "execution.eod_session_open_time",
            ),
            eod_max_quote_age_seconds=float(execution.get("eod_max_quote_age_seconds", 0.0)),
            session_calendar=(
                dict(execution["session_calendar"])
                if isinstance(execution.get("session_calendar"), dict)
                else None
            ),
            rollover_time=_optional_text(execution.get("rollover_time"), "execution.rollover_time"),
            rollover_timezone=_optional_text(execution.get("rollover_timezone"), "execution.rollover_timezone"),
            rollover_days=tuple(int(day) for day in execution.get("rollover_days", (0, 1, 2, 3, 4))),
            triple_swap_weekday=int(execution.get("triple_swap_weekday", 2)),
            triple_swap_multiplier=_number(execution.get("triple_swap_multiplier", 3.0), "execution.triple_swap_multiplier"),
            mt5=MT5Settings(
                symbol=str(mt5.get("symbol", "XAUUSD")).strip().upper(),
                path=_optional_text(mt5.get("path"), "execution.mt5.path"),
                magic=int(mt5.get("magic", 0)),
            ),
        ),
        costs=CostSettings(
            spread_price=_optional_number(costs.get("spread_price"), "costs.spread_price"),
            commission_per_lot=_optional_number(
                costs.get("commission_per_lot"), "costs.commission_per_lot"
            ),
            slippage_price=_optional_number(
                costs.get("slippage_price"), "costs.slippage_price"
            ),
            swap_per_lot_per_night=_optional_number(
                costs.get("swap_per_lot_per_night"),
                "costs.swap_per_lot_per_night",
            ),
            swap_long_per_lot_per_night=(
                None if costs.get("swap_long_per_lot_per_night") is None
                else _number(costs.get("swap_long_per_lot_per_night"), "costs.swap_long_per_lot_per_night")
            ),
            swap_short_per_lot_per_night=(
                None if costs.get("swap_short_per_lot_per_night") is None
                else _number(costs.get("swap_short_per_lot_per_night"), "costs.swap_short_per_lot_per_night")
            ),
            commission_minimum_per_order=_optional_number(
                costs.get("commission_minimum_per_order"),
                "costs.commission_minimum_per_order",
            ),
        ),
        backtest=_parse_backtest(_section(raw, "backtest")),
        project_root=project_root,
    )
    return validate_settings(settings)


def validate_settings(settings: Settings) -> Settings:
    if not settings.instrument:
        raise ConfigError("instrument must not be empty")
    if not 0 <= settings.price_decimals <= 6:
        raise ConfigError("price_decimals must be between 0 and 6")
    if (settings.data.monthly_levels_csv is None) != (
        settings.data.weekly_levels_csv is None
    ):
        raise ConfigError(
            "data.monthly_levels_csv and data.weekly_levels_csv must either both be configured or both be unset"
        )
    if (
        settings.data.monthly_levels_csv is None
        and not settings.data.legacy_period_aggregation_enabled
    ):
        raise ConfigError(
            "native Monthly and Weekly level sources are required when "
            "data.legacy_period_aggregation_enabled is false"
        )
    if settings.data.base_timeframe != "M15":
        raise ConfigError(
            "the current execution simulator requires data.base_timeframe: M15; "
            "Monthly/Weekly reference levels are loaded from their native CSV files"
        )
    from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
    try:
        ZoneInfo(settings.data.display_timezone)
    except ZoneInfoNotFoundError as exc:
        raise ConfigError(
            f"unknown IANA display timezone: {settings.data.display_timezone!r}"
        ) from exc
    if settings.account.initial_balance <= 0:
        raise ConfigError("account.initial_balance must be positive")
    if settings.account.contract_size <= 0:
        raise ConfigError("account.contract_size must be positive")
    if settings.account.currency != "USD":
        raise ConfigError("the current XAUUSD P/L model supports USD account currency only")
    if settings.account.leverage is not None and settings.account.leverage < 1:
        raise ConfigError("account.leverage must be at least 1")
    if settings.orders.lot_size <= 0:
        raise ConfigError("orders.lot_size must be positive")
    if settings.orders.buy_offset_price < 0 or settings.orders.sell_offset_price < 0:
        raise ConfigError("order offsets must not be negative")
    if settings.orders.stop_loss_pips <= 0:
        raise ConfigError("orders.stop_loss_pips must be positive")
    if settings.orders.take_profit_pips <= 0:
        raise ConfigError("orders.take_profit_pips must be positive")
    if settings.orders.max_pending_orders < 1:
        raise ConfigError("orders.max_pending_orders must be at least 1")
    if settings.orders.max_open_positions < 1:
        raise ConfigError("orders.max_open_positions must be at least 1")

    strategy = settings.strategy
    if (
        strategy.confluence_entry_reference is not None
        and strategy.confluence_entry_reference.lower() not in ALLOWED_REFERENCE_MODES
    ):
        raise ConfigError(
            "strategy.confluence_entry_reference must be one of "
            f"{ALLOWED_REFERENCE_MODES}"
        )
    if (
        strategy.line_credit_ownership is not None
        and strategy.line_credit_ownership.lower() not in ALLOWED_OWNERSHIP_MODES
    ):
        raise ConfigError(
            f"strategy.line_credit_ownership must be one of {ALLOWED_OWNERSHIP_MODES}"
        )
    if (
        strategy.refresh_position_policy is not None
        and strategy.refresh_position_policy.lower() not in ALLOWED_REFRESH_POLICIES
    ):
        raise ConfigError(
            "strategy.refresh_position_policy must be 'close_all': keeping "
            "positions across a level refresh is not an implemented policy "
            "('keep_open' is deliberately unavailable)"
        )
    if strategy.order_sides is not None:
        invalid = [side for side in strategy.order_sides if side not in ALLOWED_ORDER_SIDES]
        if invalid:
            raise ConfigError(f"strategy.order_sides has invalid values: {invalid}")

    if settings.execution.mode not in ALLOWED_EXECUTION_MODES:
        raise ConfigError(f"execution.mode must be one of {ALLOWED_EXECUTION_MODES}")
    if settings.execution.eod_close_enabled:
        from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
        execution = settings.execution
        if not execution.broker_server_timezone or not execution.broker_server_close_time:
            raise ConfigError("EOD close requires broker_server_timezone and broker_server_close_time")
        try:
            ZoneInfo(execution.broker_server_timezone)
        except ZoneInfoNotFoundError as exc:
            raise ConfigError(f"unknown broker timezone: {execution.broker_server_timezone}") from exc
        try:
            hour, minute = (int(part) for part in execution.broker_server_close_time.split(":"))
            if not (0 <= hour <= 23 and 0 <= minute <= 59) or minute % 15:
                raise ValueError
        except (ValueError, TypeError):
            raise ConfigError("broker_server_close_time must be HH:MM aligned to the M15 grid (:00, :15, :30, :45)")
        if not 15 <= execution.eod_close_buffer_minutes <= 240:
            raise ConfigError("eod_close_buffer_minutes must be between 15 and 240 for M15 execution")
        if execution.eod_close_buffer_minutes % 15:
            raise ConfigError("eod_close_buffer_minutes must be a multiple of 15 for M15 execution")
        if not execution.cancel_pending_at_eod:
            raise ConfigError("cancel_pending_at_eod must remain true when EOD flat is enabled")
        if not execution.eod_close_days or any(day not in range(7) for day in execution.eod_close_days):
            raise ConfigError("eod_close_days must contain weekday integers 0..6")
        if len(set(execution.eod_close_days)) != len(execution.eod_close_days):
            raise ConfigError("eod_close_days cannot contain duplicates")
    if settings.execution.rollover_timezone:
        from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
        try:
            ZoneInfo(settings.execution.rollover_timezone)
        except ZoneInfoNotFoundError as exc:
            raise ConfigError(f"unknown rollover timezone: {settings.execution.rollover_timezone}") from exc
    if settings.execution.rollover_time is not None:
        try:
            hour, minute = (int(part) for part in settings.execution.rollover_time.split(":"))
            if not (0 <= hour <= 23 and 0 <= minute <= 59):
                raise ValueError
        except (ValueError, TypeError):
            raise ConfigError("rollover_time must be HH:MM")
    if settings.execution.triple_swap_weekday not in range(7):
        raise ConfigError("triple_swap_weekday must be an integer from 0 to 6")
    if settings.execution.triple_swap_multiplier < 1:
        raise ConfigError("triple_swap_multiplier must be at least 1")

    backtest = settings.backtest
    if backtest.same_bar_policy not in ALLOWED_SAME_BAR_POLICIES:
        raise ConfigError(
            f"backtest.same_bar_policy must be one of {ALLOWED_SAME_BAR_POLICIES}"
        )
    if backtest.input_price_series not in ALLOWED_PRICE_SERIES:
        raise ConfigError(
            f"backtest.input_price_series must be one of {ALLOWED_PRICE_SERIES}"
        )
    if backtest.overnight_rule not in ("disabled", "enforced"):
        raise ConfigError("backtest.overnight_rule must be 'disabled' or 'enforced'")
    if backtest.overnight_rule == "enforced" and not settings.execution.eod_close_enabled:
        raise ConfigError("backtest.overnight_rule=enforced requires execution.eod_close_enabled=true")
    if settings.execution.eod_close_enabled and backtest.overnight_rule != "enforced":
        raise ConfigError("execution.eod_close_enabled=true requires backtest.overnight_rule=enforced")
    periods = backtest.periods()
    for name, (start, end) in periods.items():
        if datetime.fromisoformat(start) > datetime.fromisoformat(end):
            raise ConfigError(f"backtest period '{name}' starts after it ends")
    if periods["development"][1] >= periods["validation"][0]:
        raise ConfigError("backtest periods must not overlap")
    if periods["validation"][1] >= periods["out_of_sample"][0]:
        raise ConfigError("backtest periods must not overlap")
    return settings


def load_settings(path: str | Path | None = None, use_env: bool = True) -> Settings:
    """Load YAML config, applying env overrides for the live-trading switch."""
    config_path = Path(path or os.environ.get("BOT_CONFIG", "config/default.yaml"))
    if not config_path.exists():
        raise ConfigError(f"config file not found: {config_path}")

    project_root = (
        config_path.resolve().parent.parent
        if config_path.resolve().parent.name.lower() == "config"
        else config_path.resolve().parent
    )
    if use_env:
        env_path = project_root / ".env"
        if env_path.exists():
            load_dotenv(env_path, override=False)

    with config_path.open("r", encoding="utf-8") as handle:
        raw = yaml.safe_load(handle) or {}

    settings = settings_from_dict(raw, project_root=str(project_root))

    env_flag = os.environ.get("LIVE_TRADING_ENABLED")
    if env_flag is not None:
        enabled = env_flag.strip().lower() in {"1", "true", "yes", "on"}
        settings = replace(
            settings,
            execution=replace(settings.execution, live_trading_enabled=enabled),
        )
    return settings
