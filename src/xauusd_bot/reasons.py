"""Explicit, single-source reason codes.

Every candidate and every refused action carries one of these codes so that
output is auditable and never silently skipped.
"""

from __future__ import annotations

from enum import StrEnum


class ReasonCode(StrEnum):
    # Valid outcomes.
    VALID_CONFLUENCE = "VALID_CONFLUENCE"
    VALID_STANDALONE_MONTHLY = "VALID_STANDALONE_MONTHLY"

    # Rule C: a Weekly line without a Monthly confluence is never tradable.
    REJECTED_STANDALONE_WEEKLY = "REJECTED_STANDALONE_WEEKLY"

    # One Monthly line overlaps more than one Weekly line: no deterministic
    # pairing rule has been approved, so the candidate is blocked.
    AMBIGUOUS_CONFLUENCE = "AMBIGUOUS_CONFLUENCE"

    # Unresolved strategy settings (block order submission, not calculation).
    CONFLUENCE_TOLERANCE_UNDEFINED = "CONFLUENCE_TOLERANCE_UNDEFINED"
    CONFLUENCE_ENTRY_REFERENCE_UNDEFINED = "CONFLUENCE_ENTRY_REFERENCE_UNDEFINED"
    CONFLUENCE_OWNERSHIP_UNDEFINED = "CONFLUENCE_OWNERSHIP_UNDEFINED"
    REFRESH_POSITION_POLICY_UNDEFINED = "REFRESH_POSITION_POLICY_UNDEFINED"
    REFRESH_POSITION_NOT_CLOSED = "REFRESH_POSITION_NOT_CLOSED"
    REFRESH_CANCEL_FAILED = "REFRESH_CANCEL_FAILED"

    # Line usage.
    MONTHLY_ALREADY_USED = "MONTHLY_ALREADY_USED"
    WEEKLY_ALREADY_USED = "WEEKLY_ALREADY_USED"
    DUPLICATE_ORDER = "DUPLICATE_ORDER"
    LINE_AT_MARKET_PRICE = "LINE_AT_MARKET_PRICE"

    # Order placement rules.
    MARKET_PRICE_UNAVAILABLE = "MARKET_PRICE_UNAVAILABLE"
    LIMIT_PRICE_ON_WRONG_SIDE = "LIMIT_PRICE_ON_WRONG_SIDE"
    ORDER_SIDE_BLOCKED = "ORDER_SIDE_BLOCKED"
    NOT_SELECTED_NEAREST = "NOT_SELECTED_NEAREST"
    PENDING_ORDER_LIMIT_REACHED = "PENDING_ORDER_LIMIT_REACHED"
    OPEN_POSITION_LIMIT_REACHED = "OPEN_POSITION_LIMIT_REACHED"

    # Data availability.
    NO_COMPLETED_CANDLES = "NO_COMPLETED_CANDLES"

    # Execution guard rails.
    LIVE_TRADING_DISABLED = "LIVE_TRADING_DISABLED"
    BROKER_NOT_CONFIGURED = "BROKER_NOT_CONFIGURED"
    EOD_CLOSURE_DISABLED = "EOD_CLOSURE_DISABLED"


# Exit reasons recorded on every simulated position.
EXIT_STOP_LOSS = "STOP_LOSS"
EXIT_TAKE_PROFIT = "TAKE_PROFIT"
EXIT_CYCLE_REFRESH = "CYCLE_REFRESH"
EXIT_END_OF_DATA = "END_OF_DATA"

# Scheduled end-of-day flatten. A regular close and an early close are distinct
# events: the first is the normal daily deadline, the second comes from a
# per-date override in the session calendar.
EXIT_EOD_SESSION_CLOSE = "EOD_SESSION_CLOSE"
EXIT_EOD_EARLY_CLOSE = "EOD_EARLY_CLOSE"

# Legacy name kept for importers; it now denotes the regular scheduled close.
EXIT_SESSION_CLOSE = EXIT_EOD_SESSION_CLOSE
