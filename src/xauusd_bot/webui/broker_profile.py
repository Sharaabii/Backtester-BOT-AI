"""Persistent, explicitly hypothetical broker profile for simulation runs.

This profile is separate from config/default.yaml. Values are scenario inputs,
not verified specifications of any real broker. Only USD-denominated XAUUSD is
supported by the current P/L engine.
"""
from __future__ import annotations

import json
import os
import tempfile
from datetime import date
from pathlib import Path
from typing import Any, Mapping
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from ..config import ConfigError, Settings, validate_settings
from ..session_calendar import POLICY_ABORT, STALE_QUOTE_POLICIES

DEFAULT_BROKER_PROFILE: dict[str, Any] = {
    "schema_version": 2,
    "profile_name": "Hypothetical XAUUSD session profile",
    "profile_status": "HYPOTHETICAL_NOT_BROKER_VERIFIED",
    "simulation_only": True,
    "account": {
        "currency": "USD",
        "initial_balance": 10000.0,
        "contract_size_oz_per_lot": 100.0,
        "leverage": 100.0,
        "account_type": "custom",
        "min_lot": 0.01,
        "lot_step": 0.01,
        "max_lot": 100.0,
    },
    "instrument": {
        "symbol": "XAUUSD",
        "pip_size": 0.10,
        "tick_size": 0.01,
        "min_price_increment": 0.01,
    },
    "margin": {
        "mode": "not_modelled",
        "margin_call_percent": None,
        "stop_out_percent": None,
    },
    "session": {
        "enabled": True,
        "timezone": "America/New_York",
        "open_time": "18:00",
        "close_time": "17:00",
        "flat_buffer_minutes": 15,
        "close_days": [0, 1, 2, 3, 4],
        "cancel_pending_before_close": True,
        "daily_breaks": [],
        "max_quote_age_seconds": 0,
        "stale_quote_policy": "abort",
        "calendar": {
            "use_us_market_rules": False,
            "rule_start_year": 2000,
            "rule_end_year": 2100,
            "holidays": [],
            "early_closes": [],
        },
    },
    "costs": {
        "spread_fallback_price": 0.30,
        "commission_basis": "not_modelled",
        "commission_value": None,
        "commission_round_turn_per_lot": None,
        "commission_minimum_per_order": None,
        "slippage_basis": "per_exit_price",
        "slippage_price_per_market_exit": None,
        "swap_long_per_lot_per_night": None,
        "swap_short_per_lot_per_night": None,
        "rollover_time": "17:00",
        "rollover_timezone": "America/New_York",
        "rollover_days": [0, 1, 2, 3, 4],
        "triple_swap_weekday": 2,
        "triple_swap_multiplier": 3.0,
    },
    "warnings": [
        "All values in this profile are hypothetical simulation assumptions, not verified broker terms.",
        "100 oz per lot and 1:100 leverage are unverified assumptions; leverage is informational only and does not enforce margin calls or stop-out.",
        "The 17:00 America/New_York session close is a synthetic schedule inferred from the dataset session gaps, not verified broker hours.",
        "SIMULATED / NOT VERIFIED AGAINST A REAL BROKER: holiday and early-close dates are simulation assumptions, never broker-confirmed terms.",
        "EOD exits use the latest completed Bid/Ask quote at or before the scheduled flatten deadline. Quotes older than the configured maximum quote age abort the replay, unless the explicit 'close_at_last_quote' manual policy is selected, in which case the exit is flagged as degraded.",
        "Blank commission, slippage and swap fields are not modelled. Bid/Ask historical spread is already embedded and is not charged again.",
        "Margin, margin call and stop-out are NOT MODELLED. Leverage is informational only; no position is liquidated by a margin rule.",
        "Commission uses exactly one basis: per-lot round turn, or per-lot per side (converted to a round turn). Selecting the same charge twice is prevented by validation.",
    ],
}

ACCOUNT_TYPES = ("standard", "raw", "custom")
COMMISSION_BASES = ("per_lot_round_turn", "per_lot_per_side", "not_modelled")
SLIPPAGE_BASES = ("per_exit_price", "not_modelled")
MARGIN_MODES = ("not_modelled",)
#: The project-wide pip convention is fixed at $0.10; a profile may display a
#: different value only by changing the engine, so it is rejected here.
PIP_SIZE_FIXED = 0.10


def _number(value: Any, field: str, *, allow_negative: bool = False) -> float | None:
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        raise ValueError(f"{field} must be numeric, not boolean")
    try:
        result = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{field} must be numeric or blank") from exc
    if not result == result or result in (float("inf"), float("-inf")):
        raise ValueError(f"{field} must be finite")
    if not allow_negative and result < 0:
        raise ValueError(f"{field} must not be negative")
    return result


def _integer(value: Any, field: str) -> int:
    if isinstance(value, bool):
        raise ValueError(f"{field} must be an integer")
    try:
        parsed = int(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{field} must be an integer") from exc
    if str(value).strip() not in (str(parsed), f"+{parsed}") and not isinstance(value, int):
        try:
            if float(value) != parsed:
                raise ValueError(f"{field} must be a whole number")
        except (TypeError, ValueError) as exc:
            raise ValueError(f"{field} must be a whole number") from exc
    return parsed


def _boolean(value: Any, field: str) -> bool:
    if not isinstance(value, bool):
        raise ValueError(f"{field} must be true or false")
    return value


def _iso_date(value: Any, field: str) -> date:
    if not isinstance(value, str):
        raise ValueError(f"{field} must be an ISO date (YYYY-MM-DD)")
    try:
        return date.fromisoformat(value)
    except ValueError as exc:
        raise ValueError(f"{field} must be an ISO date (YYYY-MM-DD)") from exc


def _clock(value: Any, field: str) -> str:
    if not isinstance(value, str) or len(value) != 5 or value[2] != ":":
        raise ValueError(f"{field} must use HH:MM")
    try:
        hour, minute = int(value[:2]), int(value[3:])
    except ValueError as exc:
        raise ValueError(f"{field} must use HH:MM") from exc
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        raise ValueError(f"{field} must use HH:MM")
    return value


def validate_broker_profile(raw: Mapping[str, Any]) -> dict[str, Any]:
    if not isinstance(raw, Mapping):
        raise ValueError("broker profile must be a JSON object")
    schema_version = _integer(raw.get("schema_version", 1), "schema_version")
    if schema_version not in (1, 2):
        raise ValueError(f"unsupported broker profile schema_version: {schema_version}")
    account = raw.get("account") or {}
    session = raw.get("session") or {}
    costs = raw.get("costs") or {}
    if not all(isinstance(v, Mapping) for v in (account, session, costs)):
        raise ValueError("account, session and costs must be objects")

    currency = str(account.get("currency", "USD")).upper()
    if currency != "USD":
        raise ValueError("Only USD account currency is currently supported for XAUUSD simulation")
    initial_balance = _number(account.get("initial_balance", 10000), "account.initial_balance")
    contract = _number(account.get("contract_size_oz_per_lot", 100), "account.contract_size_oz_per_lot")
    leverage = _number(account.get("leverage", 100), "account.leverage")
    if not initial_balance or initial_balance <= 0:
        raise ValueError("account.initial_balance must be greater than zero")
    if not contract or contract <= 0:
        raise ValueError("contract size must be greater than zero")
    if not leverage or leverage < 1 or leverage > 5000:
        raise ValueError("leverage must be between 1 and 5000")

    account_type = str(account.get("account_type", "custom")).strip().lower()
    if account_type not in ACCOUNT_TYPES:
        raise ValueError(f"account.account_type must be one of {ACCOUNT_TYPES}")
    min_lot = _number(account.get("min_lot", 0.01), "account.min_lot")
    lot_step = _number(account.get("lot_step", 0.01), "account.lot_step")
    max_lot = _number(account.get("max_lot", 100.0), "account.max_lot")
    if min_lot is None or min_lot <= 0:
        raise ValueError("account.min_lot must be greater than zero")
    if lot_step is None or lot_step <= 0:
        raise ValueError("account.lot_step must be greater than zero")
    if max_lot is None or max_lot < min_lot:
        raise ValueError("account.max_lot must be at least account.min_lot")

    instrument_raw = raw.get("instrument") or {}
    if not isinstance(instrument_raw, Mapping):
        raise ValueError("instrument must be an object")
    symbol = str(instrument_raw.get("symbol") or "XAUUSD").strip().upper()
    if symbol != "XAUUSD":
        raise ValueError("this project only simulates XAUUSD")
    pip_size = _number(instrument_raw.get("pip_size", PIP_SIZE_FIXED), "instrument.pip_size")
    if pip_size is None or abs(pip_size - PIP_SIZE_FIXED) > 1e-12:
        raise ValueError(
            "instrument.pip_size is fixed at 0.10 by the project pip convention "
            "(1 pip = $0.10); a different value would misprice every stop and target"
        )
    tick_size = _number(instrument_raw.get("tick_size", 0.01), "instrument.tick_size")
    min_increment = _number(
        instrument_raw.get("min_price_increment", 0.01), "instrument.min_price_increment"
    )
    if tick_size is None or tick_size <= 0:
        raise ValueError("instrument.tick_size must be greater than zero")
    if min_increment is None or min_increment <= 0:
        raise ValueError("instrument.min_price_increment must be greater than zero")

    margin_raw = raw.get("margin") or {}
    if not isinstance(margin_raw, Mapping):
        raise ValueError("margin must be an object")
    margin_mode = str(margin_raw.get("mode", "not_modelled")).strip().lower()
    if margin_mode not in MARGIN_MODES:
        raise ValueError(
            "margin.mode only supports 'not_modelled': the engine does not simulate "
            "used margin, margin calls or stop-out, so enabling them would report "
            "results that were never applied"
        )
    margin_call = _number(margin_raw.get("margin_call_percent"), "margin.margin_call_percent")
    stop_out = _number(margin_raw.get("stop_out_percent"), "margin.stop_out_percent")
    if margin_call is not None and not 1 <= margin_call <= 1000:
        raise ValueError("margin.margin_call_percent must be between 1 and 1000")
    if stop_out is not None and not 1 <= stop_out <= 1000:
        raise ValueError("margin.stop_out_percent must be between 1 and 1000")
    if margin_call is not None or stop_out is not None:
        # Recorded for reference only; the engine never acts on them.
        margin_mode = "not_modelled"

    enabled = _boolean(session.get("enabled", True), "session.enabled")
    timezone = str(session.get("timezone", "America/New_York"))
    try:
        ZoneInfo(timezone)
    except ZoneInfoNotFoundError as exc:
        raise ValueError(f"unknown IANA session timezone: {timezone}") from exc
    close_time = _clock(session.get("close_time", "17:00"), "session.close_time")
    buffer = _integer(session.get("flat_buffer_minutes", 15), "session.flat_buffer_minutes")
    close_minutes = int(close_time[:2]) * 60 + int(close_time[3:])
    if not enabled:
        raise ValueError("V1 requires daily flat before the configured session close; the session cannot be disabled")
    if not 15 <= buffer <= 240 or buffer % 15:
        raise ValueError("flat_buffer_minutes must be a multiple of 15 between 15 and 240 for M15 execution")
    if int(close_time[3:]) % 15:
        raise ValueError("session.close_time must align to the M15 grid (:00, :15, :30, :45)")
    if buffer >= max(1, close_minutes):
        raise ValueError("flat_buffer_minutes must be earlier than the session close clock")
    days_raw = session.get("close_days", [0, 1, 2, 3, 4])
    if not isinstance(days_raw, (list, tuple)) or not days_raw:
        raise ValueError("session.close_days must be a non-empty list of weekday numbers")
    parsed_days = [_integer(day, "session.close_days entry") for day in days_raw]
    if len(set(parsed_days)) != len(parsed_days):
        raise ValueError("session.close_days cannot contain duplicates")
    days = sorted(parsed_days)
    if any(day not in range(7) for day in days):
        raise ValueError("session.close_days entries must be 0=Monday through 6=Sunday")
    if days != [0, 1, 2, 3, 4]:
        raise ValueError(
            "V1 requires a daily pre-close flat event on every weekday (Monday-Friday); "
            "the schedule cannot omit a trading weekday"
        )
    cancel_pending = _boolean(session.get("cancel_pending_before_close", True), "session.cancel_pending_before_close")
    if enabled and not cancel_pending:
        raise ValueError("cancel_pending_before_close must remain enabled to prevent overnight pending fills")

    open_time = _clock(session.get("open_time", "18:00"), "session.open_time")
    if open_time == close_time:
        raise ValueError("session.open_time must differ from the session close")
    max_quote_age = _number(session.get("max_quote_age_seconds", 0), "session.max_quote_age_seconds")
    if max_quote_age is None or max_quote_age > 3600:
        raise ValueError("max_quote_age_seconds must be between 0 and 3600")
    stale_policy = str(session.get("stale_quote_policy", POLICY_ABORT)).strip().lower()
    if stale_policy not in STALE_QUOTE_POLICIES:
        raise ValueError(
            "stale_quote_policy must be 'abort' or 'close_at_last_quote'; either way "
            "a position is never carried into the next session"
        )
    breaks_raw = session.get("daily_breaks") or []
    if not isinstance(breaks_raw, (list, tuple)):
        raise ValueError("session.daily_breaks must be a list")
    daily_breaks: list[dict[str, str]] = []
    for item in breaks_raw:
        if not isinstance(item, Mapping):
            raise ValueError("session.daily_breaks entries must be objects with start and end")
        start = _clock(item.get("start"), "session.daily_breaks.start")
        end = _clock(item.get("end"), "session.daily_breaks.end")
        start_minute = int(start[:2]) * 60 + int(start[3:])
        end_minute = int(end[:2]) * 60 + int(end[3:])
        if start_minute >= end_minute:
            raise ValueError("a daily break must start before it ends")
        daily_breaks.append({"start": start, "end": end})

    calendar_raw = session.get("calendar") or {}
    if not isinstance(calendar_raw, Mapping):
        raise ValueError("session.calendar must be an object")
    use_rules = _boolean(calendar_raw.get("use_us_market_rules", False), "session.calendar.use_us_market_rules")
    rule_start = _integer(calendar_raw.get("rule_start_year", 2000), "session.calendar.rule_start_year")
    rule_end = _integer(calendar_raw.get("rule_end_year", 2100), "session.calendar.rule_end_year")
    if not 1990 <= rule_start <= rule_end <= 2200:
        raise ValueError("session.calendar rule years must satisfy 1990 <= start <= end <= 2200")
    holidays: list[dict[str, Any]] = []
    early_closes: list[dict[str, Any]] = []
    seen_dates: set[date] = set()
    for raw_entry in calendar_raw.get("holidays") or []:
        if not isinstance(raw_entry, Mapping):
            raise ValueError("session.calendar.holidays entries must be objects")
        day = _iso_date(raw_entry.get("date"), "session.calendar.holidays.date")
        if day in seen_dates:
            raise ValueError(f"duplicate calendar date: {day.isoformat()}")
        seen_dates.add(day)
        holidays.append({
            "date": day.isoformat(),
            "description": str(raw_entry.get("description") or "")[:120],
            "source": str(raw_entry.get("source") or "broker_simulation_profile")[:120],
            "confirmed": _boolean(raw_entry.get("confirmed", False), "session.calendar.holidays.confirmed"),
        })
    for raw_entry in calendar_raw.get("early_closes") or []:
        if not isinstance(raw_entry, Mapping):
            raise ValueError("session.calendar.early_closes entries must be objects")
        day = _iso_date(raw_entry.get("date"), "session.calendar.early_closes.date")
        if day in seen_dates:
            raise ValueError(f"duplicate calendar date: {day.isoformat()}")
        seen_dates.add(day)
        early_close = _clock(raw_entry.get("close_time", close_time), "session.calendar.early_closes.close_time")
        early_buffer = _integer(
            raw_entry.get("buffer_minutes", buffer),
            "session.calendar.early_closes.buffer_minutes",
        )
        if not 15 <= early_buffer <= 240 or early_buffer % 15:
            raise ValueError("early-close buffer must be a multiple of 15 between 15 and 240")
        deadline_minutes = (int(early_close[:2]) * 60 + int(early_close[3:])) - early_buffer
        if deadline_minutes < 0 or deadline_minutes % 15:
            raise ValueError(
                "early close minus buffer must fall on the M15 grid (:00, :15, :30, :45) "
                "and stay within the day"
            )
        early_closes.append({
            "date": day.isoformat(),
            "close_time": early_close,
            "buffer_minutes": early_buffer,
            "description": str(raw_entry.get("description") or "")[:120],
            "source": str(raw_entry.get("source") or "broker_simulation_profile")[:120],
            "confirmed": _boolean(raw_entry.get("confirmed", False), "session.calendar.early_closes.confirmed"),
        })
    holidays.sort(key=lambda item: item["date"])
    early_closes.sort(key=lambda item: item["date"])

    spread = _number(costs.get("spread_fallback_price", 0.30), "costs.spread_fallback_price")
    commission_basis = str(
        costs.get("commission_basis")
        or ("not_modelled" if costs.get("commission_round_turn_per_lot") in (None, "") else "per_lot_round_turn")
    ).strip().lower()
    if commission_basis not in COMMISSION_BASES:
        raise ValueError(
            f"costs.commission_basis must be one of {COMMISSION_BASES}; per-order and "
            "percentage commission are not implemented by the current cost engine"
        )
    if "commission_value" in costs:
        commission_value = _number(costs.get("commission_value"), "costs.commission_value")
    else:
        commission_value = _number(
            costs.get("commission_round_turn_per_lot"), "costs.commission_round_turn_per_lot"
        )
    if commission_value is None:
        # A blank value means the cost is not modelled: this is never read as
        # "the broker charges zero".
        if commission_basis != "not_modelled":
            commission_basis = "not_modelled"
        commission = None
    else:
        if commission_basis == "not_modelled":
            raise ValueError(
                "commission basis is 'not_modelled' but a commission value was supplied; "
                "choose a basis or leave the value blank"
            )
        commission = (
            commission_value * 2.0
            if commission_basis == "per_lot_per_side"
            else commission_value
        )
    minimum_commission = _number(
        costs.get("commission_minimum_per_order"), "costs.commission_minimum_per_order"
    )
    if minimum_commission is not None:
        if commission_basis == "not_modelled":
            raise ValueError(
                "a per-order commission minimum needs a commission basis; "
                "it cannot be charged against an unmodelled commission"
            )
        if minimum_commission <= 0:
            raise ValueError("commission minimum must be greater than zero")
    slippage_basis = str(costs.get("slippage_basis") or "per_exit_price").strip().lower()
    if slippage_basis not in SLIPPAGE_BASES:
        raise ValueError(
            f"costs.slippage_basis must be one of {SLIPPAGE_BASES}; entry slippage and "
            "per-lot slippage are not implemented by the current cost engine"
        )
    slippage = _number(costs.get("slippage_price_per_market_exit"), "costs.slippage_price_per_market_exit")
    if slippage is None:
        slippage_basis = "not_modelled"
    elif slippage_basis == "not_modelled":
        raise ValueError(
            "slippage basis is 'not_modelled' but a slippage value was supplied"
        )
    swap_long = _number(costs.get("swap_long_per_lot_per_night"), "costs.swap_long_per_lot_per_night", allow_negative=True)
    swap_short = _number(costs.get("swap_short_per_lot_per_night"), "costs.swap_short_per_lot_per_night", allow_negative=True)
    rollover_time = _clock(costs.get("rollover_time", close_time), "costs.rollover_time")
    rollover_timezone = str(costs.get("rollover_timezone", timezone))
    try:
        ZoneInfo(rollover_timezone)
    except ZoneInfoNotFoundError as exc:
        raise ValueError(f"unknown IANA rollover timezone: {rollover_timezone}") from exc
    rollover_days_raw = costs.get("rollover_days", [0, 1, 2, 3, 4])
    if not isinstance(rollover_days_raw, (list, tuple)) or not rollover_days_raw:
        raise ValueError("costs.rollover_days must be a non-empty list of weekday numbers")
    rollover_days = sorted(_integer(day, "costs.rollover_days entry") for day in rollover_days_raw)
    if len(set(rollover_days)) != len(rollover_days) or any(day not in range(7) for day in rollover_days):
        raise ValueError("costs.rollover_days must contain unique weekday integers 0..6")
    triple_day = _integer(costs.get("triple_swap_weekday", 2), "costs.triple_swap_weekday")
    triple_multiplier = _number(costs.get("triple_swap_multiplier", 3.0), "costs.triple_swap_multiplier")
    if triple_day not in range(7):
        raise ValueError("triple_swap_weekday must be 0=Monday through 6=Sunday")
    if triple_multiplier is None or triple_multiplier < 1 or triple_multiplier > 7:
        raise ValueError("triple_swap_multiplier must be between 1 and 7")

    name = str(raw.get("profile_name", "Hypothetical XAUUSD profile")).strip()[:80]
    if not name:
        raise ValueError("profile_name must not be empty")
    return {
        "schema_version": 2,
        "profile_name": name,
        "profile_status": "HYPOTHETICAL_NOT_BROKER_VERIFIED",
        "simulation_only": True,
        "account": {
            "currency": "USD",
            "initial_balance": initial_balance,
            "contract_size_oz_per_lot": contract,
            "leverage": leverage,
            "account_type": account_type,
            "min_lot": min_lot,
            "lot_step": lot_step,
            "max_lot": max_lot,
        },
        "instrument": {
            "symbol": symbol,
            "pip_size": PIP_SIZE_FIXED,
            "tick_size": tick_size,
            "min_price_increment": min_increment,
        },
        "margin": {
            "mode": margin_mode,
            "margin_call_percent": margin_call,
            "stop_out_percent": stop_out,
            "enforcement": "NOT_MODELLED_REPORT_ONLY_VALUES_IF_PRESENT",
        },
        "session": {
            "enabled": enabled,
            "timezone": timezone,
            "open_time": open_time,
            "close_time": close_time,
            "flat_buffer_minutes": buffer,
            "close_days": days,
            "cancel_pending_before_close": True,
            "daily_breaks": daily_breaks,
            "max_quote_age_seconds": max_quote_age,
            "stale_quote_policy": stale_policy,
            "calendar": {
                "use_us_market_rules": use_rules,
                "rule_start_year": rule_start,
                "rule_end_year": rule_end,
                "holidays": holidays,
                "early_closes": early_closes,
            },
        },
        "costs": {
            "spread_fallback_price": spread,
            "commission_basis": commission_basis,
            "commission_value": commission_value,
            "commission_round_turn_per_lot": commission,
            "commission_minimum_per_order": minimum_commission,
            "slippage_basis": slippage_basis,
            "slippage_price_per_market_exit": slippage,
            "swap_long_per_lot_per_night": swap_long,
            "swap_short_per_lot_per_night": swap_short,
            "rollover_time": rollover_time,
            "rollover_timezone": rollover_timezone,
            "rollover_days": rollover_days,
            "triple_swap_weekday": triple_day,
            "triple_swap_multiplier": triple_multiplier,
        },
        "warnings": list(DEFAULT_BROKER_PROFILE["warnings"]),
    }


class BrokerProfileStore:
    def __init__(self, path: str | Path):
        self.path = Path(path)

    def load(self) -> dict[str, Any]:
        if not self.path.exists():
            return validate_broker_profile(DEFAULT_BROKER_PROFILE)
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            return validate_broker_profile(data)
        except (OSError, json.JSONDecodeError, ValueError) as exc:
            raise ValueError(f"stored broker simulation profile is invalid: {exc}") from exc

    def save(self, raw: Mapping[str, Any]) -> dict[str, Any]:
        profile = validate_broker_profile(raw)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, temp_name = tempfile.mkstemp(prefix=".broker-profile-", suffix=".tmp", dir=self.path.parent)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(profile, handle, ensure_ascii=False, indent=2)
                handle.write("\n")
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temp_name, self.path)
        except Exception:
            try:
                os.unlink(temp_name)
            except OSError:
                pass
            raise
        return profile


def apply_broker_profile(settings: Settings, profile: Mapping[str, Any]) -> Settings:
    """Return a per-run simulation Settings copy; YAML is never edited."""
    if settings.execution.mode != "simulation" or settings.execution.live_trading_enabled:
        raise ValueError("broker simulation profiles may only be applied to non-live simulation runs")
    value = validate_broker_profile(profile)
    account = value["account"]
    session = value["session"]
    costs = value["costs"]
    enabled = bool(session["enabled"])
    updated = settings.__class__(
        **{
            **settings.__dict__,
            "account": settings.account.__class__(
                initial_balance=float(account["initial_balance"]),
                contract_size=float(account["contract_size_oz_per_lot"]),
                currency=str(account["currency"]),
                leverage=float(account["leverage"]),
            ),
            "execution": settings.execution.__class__(
                **{
                    **settings.execution.__dict__,
                    "eod_close_enabled": enabled,
                    "broker_server_timezone": session["timezone"] if enabled else None,
                    "broker_server_close_time": session["close_time"] if enabled else None,
                    "eod_close_buffer_minutes": int(session["flat_buffer_minutes"]),
                    "eod_close_days": tuple(session["close_days"]),
                    "cancel_pending_at_eod": True,
                    "eod_session_open_time": session["open_time"] if enabled else None,
                    "eod_max_quote_age_seconds": float(session["max_quote_age_seconds"]),
                    "session_calendar": (
                        {
                            "enabled": True,
                            "timezone": session["timezone"],
                            "open_time": session["open_time"],
                            "close_time": session["close_time"],
                            "flat_buffer_minutes": int(session["flat_buffer_minutes"]),
                            "close_days": list(session["close_days"]),
                            "daily_breaks": list(session["daily_breaks"]),
                            "max_quote_age_seconds": float(session["max_quote_age_seconds"]),
                            "stale_quote_policy": session["stale_quote_policy"],
                            "calendar": dict(session["calendar"]),
                        }
                        if enabled
                        else None
                    ),
                    "rollover_time": costs["rollover_time"],
                    "rollover_timezone": costs["rollover_timezone"],
                    "rollover_days": tuple(costs["rollover_days"]),
                    "triple_swap_weekday": int(costs["triple_swap_weekday"]),
                    "triple_swap_multiplier": float(costs["triple_swap_multiplier"]),
                }
            ),
            "costs": settings.costs.__class__(
                spread_price=costs["spread_fallback_price"],
                commission_per_lot=costs["commission_round_turn_per_lot"],
                commission_minimum_per_order=costs["commission_minimum_per_order"],
                slippage_price=costs["slippage_price_per_market_exit"],
                swap_per_lot_per_night=None,
                swap_long_per_lot_per_night=costs["swap_long_per_lot_per_night"],
                swap_short_per_lot_per_night=costs["swap_short_per_lot_per_night"],
            ),
            "backtest": settings.backtest.__class__(
                **{
                    **settings.backtest.__dict__,
                    "overnight_rule": "enforced" if enabled else "disabled",
                    "overnight_rule_reason": (
                        "disabled in the hypothetical broker simulation profile"
                        if not enabled
                        else "simulated flat-before-close schedule is enabled; schedule is not broker-verified"
                    ),
                }
            ),
        }
    )
    return validate_settings(updated)
