"""Historical backtest engine.

One chronological pass. At every bar the strategy sees only levels from periods
that closed at or before that bar's open, so no completed-but-later candle can
influence a decision. The same ``Strategy`` object that serves paper replay
produces every candidate; there is no simplified second strategy.

The replay is deterministic: the same candles and settings always produce the
same trade log, byte for byte after JSON serialisation.
"""

from __future__ import annotations

import csv
import hashlib
import inspect
import os
from bisect import bisect_right
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo
from pathlib import Path
from typing import Iterable, Sequence
from .market_data import BidAskCandle


from .broker import CancelOutcome, ExitPriceBasis, PaperBroker
from .confluence import CandidateKind
from .config import Settings
from .levels import LevelSet, compute_levels
from .market_data import Candle, Timeframe, aggregate, completed_periods
from .metrics import compute_metrics
from .orders import PendingOrder
from .reasons import (
    EXIT_EOD_EARLY_CLOSE,
    EXIT_EOD_SESSION_CLOSE,
    ReasonCode,
)
from .session_calendar import (
    POLICY_ABORT,
    POLICY_CLOSE_AT_LAST_QUOTE,
    STATUS_EARLY_CLOSE,
    QuoteSnapshot,
    ScheduledDeadline,
    SessionCalendar,
    build_calendar,
)
from .state import BotState
from .streaming import (
    BarOpenEvent,
    CompletedCandleEvent,
    MemoryReplayFeed,
    ReplayDataError,
    ReplayFeed,
)
from .period_sources import PeriodSourceError
from .systems import TradingRuntime
from .strategy import Strategy  # patchable factory seam for deterministic tests


class BacktestError(ValueError):
    """Raised when a replay cannot be run with the supplied data."""


@dataclass
class PreparedData:
    """Aggregated level timelines for a whole history, reusable across runs."""

    monthly_sets: list[LevelSet]
    monthly_ends: list[datetime]
    weekly_sets: list[LevelSet]
    weekly_ends: list[datetime]


@dataclass
class BacktestResult:
    instrument: str
    settings: dict[str, object]
    start: str | None
    end: str | None
    bars: int
    cycles: list[dict[str, object]] = field(default_factory=list)
    evaluations: list[dict[str, object]] = field(default_factory=list)
    order_events: list[dict[str, object]] = field(default_factory=list)
    trades: list[ClosedTrade] = field(default_factory=list)
    metrics: dict[str, object] = field(default_factory=dict)
    equity_curve: list[dict[str, object]] = field(default_factory=list)
    ambiguous_details: list[dict[str, object]] = field(default_factory=list)
    missing_settings: tuple[str, ...] = ()
    performance_valid: bool = False
    warnings: tuple[str, ...] = ()
    label: str = ""
    data_sources: dict[str, object] = field(default_factory=dict)
    trade_analysis: dict[str, object] = field(default_factory=dict)

    def to_dict(self) -> dict[str, object]:
        return {
            "label": self.label,
            "instrument": self.instrument,
            "settings": self.settings,
            "start": self.start,
            "end": self.end,
            "bars": self.bars,
            "cycles": self.cycles,
            "evaluations": self.evaluations,
            "order_events": self.order_events,
            "trades": [trade.to_dict() for trade in self.trades],
            "metrics": self.metrics,
            "equity_curve": self.equity_curve,
            "ambiguous_details": self.ambiguous_details,
            "missing_settings": list(self.missing_settings),
            "performance_valid": self.performance_valid,
            "warnings": list(self.warnings),
            "data_sources": self.data_sources,
            "trade_analysis": self.trade_analysis,
        }

    def summary(self) -> dict[str, object]:
        """Compact per-period record used by the experiments table."""
        metrics = self.metrics
        return {
            "label": self.label,
            "start": self.start,
            "end": self.end,
            "bars": self.bars,
            "trades": metrics.get("trades"),
            "wins": metrics.get("wins"),
            "losses": metrics.get("losses"),
            "win_rate": metrics.get("win_rate"),
            "gross_profit": metrics.get("gross_profit"),
            "total_costs": metrics.get("total_costs"),
            "net_profit": metrics.get("net_profit"),
            "return_percent": metrics.get("return_percent"),
            "profit_factor": metrics.get("profit_factor"),
            "max_balance_drawdown": metrics.get("max_balance_drawdown"),
            "max_equity_drawdown": metrics.get("max_equity_drawdown"),
            "max_consecutive_losses": metrics.get("max_consecutive_losses"),
            "expectancy": metrics.get("average_trade"),
            "trades_per_year": metrics.get("trades_per_year"),
            "ambiguous_executions": metrics.get("ambiguous_executions"),
            "opportunities": metrics.get("candidates"),
            "performance_valid": self.performance_valid,
        }


class RefreshCancelFailed(BacktestError):
    """A level refresh could not prove that every stale order was gone.

    The replay stops *before* ``process_bar`` for the refresh bar, so an order
    whose cancellation was not confirmed can never fill on that bar or on a
    later one. ``details`` carries the structured audit (reason, refresh time,
    the failed and previous cycle ids, and every problem order's cancel outcome
    plus its re-read ``is_pending`` state, together with a snapshot of the
    operational state that was kept). ``partial`` is the audit accumulated up
    to the stop: cycles, order events, evaluations and warnings.
    """

    def __init__(self, details: dict[str, object], partial: "BacktestResult") -> None:
        self.details = details
        self.partial = partial
        orders = details.get("orders") or []
        described = "; ".join(
            f"{item['order_id']} outcome={item['outcome']} "
            f"is_pending={item['is_pending']}"
            for item in orders  # type: ignore[union-attr]
        )
        super().__init__(
            f"{details['reason']} at {details['time']} while refreshing cycle "
            f"{details['previous_cycle_id']} -> {details['cycle_id']}: {described}. "
            "The replay stopped before the refresh bar was processed."
        )


def prepare_data(candles: Sequence[Candle], settings: Settings) -> PreparedData:
    """Aggregate the *whole* history once, so sub-period runs keep warm-up."""
    if not candles:
        raise BacktestError("no candles available")
    monthly_bars = aggregate(candles, Timeframe.MONTHLY)
    weekly_bars = aggregate(candles, Timeframe.WEEKLY)
    monthly_pairs = completed_periods(monthly_bars, Timeframe.MONTHLY)
    weekly_pairs = completed_periods(weekly_bars, Timeframe.WEEKLY)
    return PreparedData(
        monthly_sets=[compute_levels(candle, Timeframe.MONTHLY, settings.instrument) for _, candle in monthly_pairs],
        monthly_ends=[end for end, _ in monthly_pairs],
        weekly_sets=[compute_levels(candle, Timeframe.WEEKLY, settings.instrument) for _, candle in weekly_pairs],
        weekly_ends=[end for end, _ in weekly_pairs],
    )


def _consume_line_credits(
    state: BotState, order: PendingOrder, settings: Settings
) -> None:
    """Consume lines only on execution, never on placement.

    A standalone Monthly fill consumes only that Monthly line's credit. A
    confluence fill consumes BOTH the Monthly and Weekly lines' credits for the
    filled trade direction (first-touch selection does not change this).
    """
    if order.kind == CandidateKind.STANDALONE_MONTHLY.value:
        if order.monthly_level_id:
            state.mark_line_used(
                order.monthly_level_id, order.order_id, order.cycle_id, order.side
            )
        return
    if order.kind != CandidateKind.CONFLUENCE.value:
        return
    # Zone-wide directional credit consumption: both members, same direction.
    state.mark_lines_used(
        [order.monthly_level_id or "", order.weekly_level_id or ""],
        order.order_id,
        order.cycle_id,
        order.side,
    )


def _cost_warnings(settings: Settings, *, real_mode: bool = False) -> list[str]:
    warnings: list[str] = []
    modelled = settings.costs.modelled()
    if not modelled["spread"]:
        warnings.append(
            "Spread is NOT modelled (explicitly zero): results are optimistic "
            "and cannot be described as net real-world performance."
        )
    if not modelled["commission"]:
        warnings.append("Commission is NOT modelled (no broker schedule configured).")
    if not modelled["slippage"]:
        warnings.append("Slippage is NOT modelled (assumed zero on market exits).")
    if not modelled["swap"]:
        warnings.append("Swap is NOT modelled.")
    if settings.backtest.overnight_rule != "enforced":
        warnings.append(
            "The overnight-flat rule was NOT simulated: "
            + settings.backtest.overnight_rule_reason
            + "."
        )
    elif "not broker-verified" in settings.backtest.overnight_rule_reason.lower():
        warnings.append(
            "Session close is enforced using a HYPOTHETICAL broker-simulation schedule, not verified broker hours."
        )
    series = settings.backtest.input_price_series

    def _bidask_warning() -> str:
        return (
            "Historical Bid and Ask OHLC are used directly: the spread is embedded "
            "in those quotes and the configured fixed spread is never charged a "
            "second time."
        )

    if series == "bid":
        if real_mode:
            warnings.append(_bidask_warning())
        else:
            warnings.append(
                "The CSV is treated as BID; the ask side is reconstructed with the "
                "configured fixed spread."
            )
    elif series == "ask":
        if real_mode:
            warnings.append(_bidask_warning())
        else:
            warnings.append(
                "The CSV is treated as ASK; the bid side is reconstructed with the "
                "configured fixed spread."
            )
    elif series == "mid":
        if real_mode:
            warnings.append(_bidask_warning())
        else:
            warnings.append(
                "The CSV is treated as MID; both sides are reconstructed with the "
                "configured fixed spread."
            )
    return warnings


def _missed_session_flat_date(
    settings: Settings,
    previous_close_utc: datetime,
    current_open_utc: datetime,
    flattened_sessions: set[str],
) -> tuple[str, datetime] | None:
    """Find a mandatory pre-close deadline skipped by a data/session gap.

    We cannot invent a close quote if the expected M15 close-window bar is
    absent. If an order or position is still active after the configured
    deadline, the replay must abort instead of silently carrying it overnight.
    """
    execution = settings.execution
    if not execution.eod_close_enabled:
        return None
    if not execution.broker_server_timezone or not execution.broker_server_close_time:
        return None
    zone = ZoneInfo(execution.broker_server_timezone)
    previous = (
        previous_close_utc.replace(tzinfo=timezone.utc)
        if previous_close_utc.tzinfo is None
        else previous_close_utc.astimezone(timezone.utc)
    )
    current = (
        current_open_utc.replace(tzinfo=timezone.utc)
        if current_open_utc.tzinfo is None
        else current_open_utc.astimezone(timezone.utc)
    )
    if current <= previous:
        return None
    previous_day = previous.astimezone(zone).date()
    current_day = current.astimezone(zone).date()
    hour, minute = (int(part) for part in execution.broker_server_close_time.split(":"))
    close_clock = time(hour, minute)
    day = previous_day
    while day <= current_day:
        if day.weekday() in execution.eod_close_days:
            close_local = datetime.combine(day, close_clock, tzinfo=zone)
            deadline_local = close_local - timedelta(minutes=execution.eod_close_buffer_minutes)
            deadline_utc = deadline_local.astimezone(timezone.utc)
            key = day.isoformat()
            if previous <= deadline_utc < current and key not in flattened_sessions:
                return key, deadline_utc
        day += timedelta(days=1)
    return None


def _session_flat_window(settings: Settings, when: datetime) -> tuple[bool, str | None]:
    """Return whether this bar open is within the configured pre-close window.

    ``when`` is the M15 bar OPEN timestamp (naive UTC in the data contract).
    The profile's IANA timezone makes DST transitions explicit.
    """
    execution = settings.execution
    if not execution.eod_close_enabled:
        return False, None
    if not execution.broker_server_timezone or not execution.broker_server_close_time:
        return False, None
    moment = when.replace(tzinfo=timezone.utc) if when.tzinfo is None else when.astimezone(timezone.utc)
    local = moment.astimezone(ZoneInfo(execution.broker_server_timezone))
    if local.weekday() not in execution.eod_close_days:
        return False, None
    hour, minute = (int(part) for part in execution.broker_server_close_time.split(":"))
    close_minutes = hour * 60 + minute
    local_minutes = local.hour * 60 + local.minute
    cutoff = close_minutes - execution.eod_close_buffer_minutes
    if cutoff <= local_minutes < close_minutes:
        return True, local.date().isoformat()
    return False, None


class EODQuoteUnavailable(BacktestError):
    """The scheduled flat deadline has no quote fresh enough to close safely.

    The replay stops *before* any later candle is processed.  ``partial`` keeps
    every fill, credit, pending order and open position so the abort is fully
    auditable; the position is never silently carried into the next session.
    """

    def __init__(self, details: dict[str, object], partial: "BacktestResult") -> None:
        self.details = details
        self.partial = partial
        super().__init__(
            "no executable quote at the scheduled flatten deadline "
            f"{details.get('deadline_utc')} for session {details.get('session_date')}: "
            f"last valid quote {details.get('quote_timestamp')} "
            f"(age {details.get('quote_age_seconds')}s, max {details.get('max_quote_age_seconds')}s); "
            f"open positions {details.get('open_position_tickets')}, "
            f"pending orders {details.get('order_ids')}"
        )


class EODFlatIncomplete(BacktestError):
    """A scheduled EOD event ran but exposure remained afterwards."""

    def __init__(self, details: dict[str, object], partial: "BacktestResult") -> None:
        self.details = details
        self.partial = partial
        super().__init__(
            "session-flat verification failed for "
            f"{details.get('session_date')}: open positions "
            f"{details.get('open_position_tickets')}, pending orders "
            f"{details.get('order_ids')}"
        )


class _EodScheduler:
    """Timeline of mandatory flat deadlines, independent of candle presence.

    Deadlines come from the calendar alone.  One becomes due when the replay's
    known time reaches it: the close of a completed bar, or the open of the next
    bar when the bar that would have closed at the deadline is missing.  The
    quote used is the latest completed Bid/Ask snapshot at or before the
    deadline, so a bar labelled 16:30 supplies the exact 16:45 quote through its
    close and no later price is ever used.
    """

    def __init__(self, calendar: SessionCalendar) -> None:
        self.calendar = calendar
        self.quote: QuoteSnapshot | None = None
        self.prior_quote: QuoteSnapshot | None = None
        self._deadlines = calendar.deadlines(
            datetime(1990, 1, 1, tzinfo=timezone.utc),
            datetime(2100, 1, 1, tzinfo=timezone.utc),
        )
        self._next: ScheduledDeadline | None = next(self._deadlines, None)
        self._started = False
        self._blocked_day = None
        self._blocked_from = None
        self._blocked_close = None

    @staticmethod
    def _aware(moment: datetime) -> datetime:
        return (
            moment.replace(tzinfo=timezone.utc)
            if moment.tzinfo is None
            else moment.astimezone(timezone.utc)
        )

    def observe(
        self,
        moment: datetime,
        bid: float,
        ask: float,
        *,
        source: str,
        candle_open: datetime,
        real_bid_ask: bool,
    ) -> None:
        stamp = self._aware(moment)
        if not self._started:
            # Deadlines already past when the replay begins cannot be enforced;
            # drop them instead of firing them with a stale first quote.
            self._started = True
            while self._next is not None and self._next.deadline_utc < stamp:
                self._next = next(self._deadlines, None)
        self.prior_quote = self.quote
        self.quote = QuoteSnapshot(
            timestamp=stamp,
            bid=bid,
            ask=ask,
            source=source,
            candle_open=candle_open,
            real_bid_ask=real_bid_ask,
        )

    def quote_for(self, deadline: ScheduledDeadline) -> QuoteSnapshot | None:
        """Latest quote available at or before the deadline (never later).

        Aligned deadlines use the quote that just completed at that instant.
        A deadline that falls inside a bar uses the previous completed quote,
        because the bar's close is only knowable after the deadline.
        """
        for candidate in (self.quote, self.prior_quote):
            if candidate is not None and candidate.timestamp <= deadline.deadline_utc:
                return candidate
        return None

    def due(self, moment: datetime) -> list[ScheduledDeadline]:
        now = self._aware(moment)
        if not self._started:
            self._started = True
            while self._next is not None and self._next.deadline_utc < now:
                self._next = next(self._deadlines, None)
        ready: list[ScheduledDeadline] = []
        while self._next is not None and self._next.deadline_utc <= now:
            ready.append(self._next)
            self._next = next(self._deadlines, None)
        return ready

    def block(self, deadline: ScheduledDeadline) -> None:
        self._blocked_day = deadline.session_date
        self._blocked_from = deadline.deadline_local
        self._blocked_close = deadline.close_local

    def entry_blocked(self, moment: datetime) -> bool:
        local = self._aware(moment).astimezone(self.calendar.zone)
        if self.calendar.closed_window(local):
            return True
        if self._blocked_day == local.date() and self._blocked_from is not None:
            return self._blocked_from.time() <= local.time() < self._blocked_close.time()
        return False


class PendingInvalidationFailed(BacktestError):
    """A sibling pending order could not be invalidated after a confluence fill.

    The replay stops before any further bar is processed. ``details`` carries
    the audit and ``partial`` is the accumulated result up to the stop.
    """

    def __init__(self, details: dict[str, object], partial: "BacktestResult") -> None:
        self.details = details
        self.partial = partial
        super().__init__(
            f"{details.get('reason')} at {details.get('time')} while invalidating "
            f"sibling order(s): {details.get('order_ids')}"
        )


class SessionCloseMissed(BacktestError):
    """A required pre-close bar was absent while broker exposure remained."""

    def __init__(self, details: dict[str, object], partial: "BacktestResult") -> None:
        self.details = details
        self.partial = partial
        super().__init__(
            "mandatory session-flat window was missed for local date "
            f"{details.get('local_session_date')}; active broker exposure remains"
        )


def run_replay(
    feed: ReplayFeed,
    settings: Settings,
    *,
    start: datetime | None = None,
    end: datetime | None = None,
    label: str = "",
    event_sink: object | None = None,
) -> BacktestResult:
    """Strictly sequential open/close replay over a single-pass feed.

    Three explicit temporal phases per M15 bar:

    * **Phase A - bar open (time T).** Only the bar's open price and the period
      level sets whose ``period_end <= T`` are visible.  Candidate generation,
      eligibility and order planning never receive the High, Low or Close of
      ``[T, T + 15m)``.
    * **Phase B - intrabar execution.** The completed candle is handed to the
      broker, which evaluates the orders and positions that were active during
      the interval.  An order placed at T may legitimately fill in this same
      candle if its limit is reached after the opening instant.
    * **Phase C - bar close.** Confirmed fills are recorded and credited and
      siblings are invalidated. In native-source mode the completed M15 candle
      is deliberately ignored by the Monthly/Weekly level feed; period levels
      come only from the completed native 1M/1W CSV candles.

    Bars before ``start`` are still consumed (warm-up) so the requested window
    opens with genuine completed-period levels, but they never trade.
    """
    state = BotState(instrument=settings.instrument)
    # The optional ledger is an observational sink. It is never read by the
    # strategy, never changes BotState, and is absent from normal in-memory
    # library calls unless a caller explicitly supplies a per-run writer.
    def emit_ledger_event(
        event_type: str,
        *,
        occurred_at: datetime | str | None,
        source_system: str,
        payload: dict[str, object] | None = None,
        candle_id: str | None = None,
        line_snapshot_ids: dict[str, str | None] | None = None,
        line_ids: list[str] | None = None,
        candidate_id: str | None = None,
        decision_id: str | None = None,
        order_id: str | None = None,
        fill_id: str | None = None,
        trade_id: str | None = None,
    ) -> None:
        if event_sink is None:
            return
        emitter = getattr(event_sink, "emit", None)
        if not callable(emitter):
            raise TypeError("event_sink must expose emit(event_type, **fields)")
        emitter(
            event_type,
            occurred_at=occurred_at,
            source_system=source_system,
            payload=payload or {},
            candle_id=candle_id,
            line_snapshot_ids=line_snapshot_ids,
            line_ids=line_ids,
            candidate_id=candidate_id,
            decision_id=decision_id,
            order_id=order_id,
            fill_id=fill_id,
            trade_id=trade_id,
        )

    # Compose the five independent application systems. The replay loop below
    # is the orchestrator; the systems themselves communicate only through
    # candle events, numeric line snapshots, strategy decisions, broker events
    # and post-run trade records.
    # Build the New York session calendar before replay from configuration only.
    eod_calendar = build_calendar(settings.execution)
    try:
        runtime = TradingRuntime.for_replay(
            feed,
            settings,
            calendar=eod_calendar,
            strategy_factory=Strategy,
            broker_factory=PaperBroker,
        )
    except PeriodSourceError as exc:
        raise BacktestError(f"native period-level source validation failed: {exc}") from exc
    except ValueError as exc:
        raise BacktestError(str(exc)) from exc

    data_system = runtime.data
    period_levels = runtime.levels
    strategy = runtime.trading
    broker = runtime.execution
    native_period_sources = settings.monthly_levels_path() is not None

    result = BacktestResult(
        instrument=settings.instrument,
        settings=settings.to_dict(),
        start=None,
        end=None,
        bars=0,
        missing_settings=settings.missing_settings(),
        performance_valid=not settings.missing_settings(),
        label=label,
    )
    execution_path = data_system.path
    execution_metadata: dict[str, object] = {
        "role": "execution_only",
        "timeframe": settings.data.base_timeframe,
        "path": str(execution_path) if execution_path is not None else None,
        "sha256": None,
    }
    if execution_path is not None:
        source_path = Path(execution_path)
        if source_path.is_file():
            digest = hashlib.sha256()
            with source_path.open("rb") as source_handle:
                for chunk in iter(lambda: source_handle.read(1024 * 1024), b""):
                    digest.update(chunk)
            execution_metadata["sha256"] = digest.hexdigest()
    result.data_sources = {
        "timestamp_convention": "source timestamps and engine clock are UTC; internal datetimes are naive UTC",
        "display_timezone": settings.data.display_timezone,
        "session_timezone": (
            eod_calendar.timezone if eod_calendar is not None else None
        ),
        "execution": execution_metadata,
        "period_levels": (
            period_levels.metadata
            if native_period_sources
            else {
                "source_mode": "in_memory_compatibility_aggregator",
                "note": "test/library compatibility only; not used by the shipped project configuration",
            }
        ),
        "systems": {
            "architecture": "modular_monolith",
            "data": data_system.to_dict(),
            "levels": "numeric_only_no_chart_or_image_input",
            "trading": "pure_decision_system_no_broker_or_file_access",
            "execution": broker.to_dict(),
            "analysis": {
                "system": "post_execution_trade_analysis",
                "display_timezone": settings.data.display_timezone,
                "strategy_feedback_enabled": False,
            },
        },
    }
    initial_balance = settings.account.initial_balance
    emit_ledger_event(
        "REPLAY_STARTED",
        occurred_at=None,
        source_system="backtest",
        payload={
            "requested_start": start.isoformat(sep=" ") if start else None,
            "requested_end": end.isoformat(sep=" ") if end else None,
            "label": label,
            "execution_timeframe": settings.data.base_timeframe,
            "native_period_sources": period_levels.metadata if native_period_sources else None,
        },
    )

    order_stats = {
        "placed": 0,
        "filled": 0,
        "cancelled_refresh": 0,
        "cancelled_session_close": 0,
        "session_flat_events": 0,
        "session_flat_positions_closed": 0,
        "eod_events": 0,
        "eod_regular": 0,
        "eod_early": 0,
        "eod_no_exposure": 0,
        "eod_data_gap_no_position": 0,
        "eod_stale_rejected": 0,
        "eod_aborts": 0,
        "eod_degraded_exits": 0,
        "eod_positions_closed": 0,
        "eod_pending_cancelled": 0,
        "cancelled_end_of_data": 0,
        "expired_unfilled": 0,
    }
    exit_reasons: Counter[str] = Counter()
    # Audit counters for an aborted refresh: how much of the replay actually
    # ran, and which bar was fully processed last. They never influence a
    # decision; they only describe the stop in the persisted audit.
    bars_processed = 0
    warmup_bars = 0
    last_processed: Candle | None = None
    first_traded: datetime | None = None
    current_pair: tuple[str, str] | None = None
    flattened_sessions: set[str] = set()
    eod_scheduler = _EodScheduler(eod_calendar) if eod_calendar is not None else None
    eod_quote_ages: list[float] = []
    # Session dates whose flat exit used a quote older than the configured
    # tolerance under the explicit ``close_at_last_quote`` manual policy.
    degraded_dates: list[str] = []
    candidate_contexts: dict[str, dict[str, object]] = {}
    order_contexts: dict[str, dict[str, object]] = {}
    fill_contexts: dict[tuple[str, str], str] = {}
    active_execution_candle_id: str | None = None

    def record_order_event(event: dict[str, object]) -> None:
        """Keep the existing result audit and mirror it to the run ledger."""
        result.order_events.append(event)
        action = str(event.get("action") or "UNKNOWN").upper()
        event_types = {
            "PLACED": "ORDER_PLACED",
            "FILLED": "ORDER_FILLED",
            "CANCELLED": "ORDER_CANCELLED",
            "CANCEL_FAILED": "ORDER_CANCEL_FAILED",
            "REFRESH_BLOCKED": "REFRESH_BLOCKED",
            "EOD_NO_EXPOSURE": "EOD_NO_EXPOSURE",
            "EOD_QUOTE_UNAVAILABLE": "EOD_QUOTE_UNAVAILABLE",
            "EOD_FLAT_INCOMPLETE": "EOD_FLAT_INCOMPLETE",
            "SESSION_FLAT": "SESSION_FLATTENED",
        }
        event_type = event_types.get(action)
        if event_type is None:
            return
        order_id = str(event.get("order_id")) if event.get("order_id") is not None else None
        context = order_contexts.get(order_id or "", {})
        ticket = str(event.get("ticket")) if event.get("ticket") is not None else None
        fill_id = None
        trade_id = None
        if action == "FILLED" and order_id and ticket:
            fill_id = f"{order_id}|{ticket}|{event.get('time', '')}"
            trade_id = f"{order_id}|{ticket}"
            fill_contexts[(order_id, ticket)] = fill_id
        occurred_at = event.get("time")
        emit_ledger_event(
            event_type,
            occurred_at=occurred_at if isinstance(occurred_at, (str, datetime)) else None,
            source_system="execution",
            payload=dict(event),
            candle_id=(
                str(event.get("candle_id"))
                if event.get("candle_id") is not None
                else active_execution_candle_id
            ),
            line_snapshot_ids=context.get("line_snapshot_ids") if isinstance(context.get("line_snapshot_ids"), dict) else None,
            line_ids=context.get("line_ids") if isinstance(context.get("line_ids"), list) else None,
            candidate_id=(str(context.get("candidate_id")) if context.get("candidate_id") is not None else None),
            decision_id=(str(context.get("decision_id")) if context.get("decision_id") is not None else None),
            order_id=order_id,
            fill_id=fill_id,
            trade_id=trade_id,
        )

    def record_trade(trade: ClosedTrade) -> None:
        result.trades.append(trade)
        exit_reasons[trade.exit_reason] += 1
        result.equity_curve.append(
            {
                "time": trade.exit_time.isoformat(sep=" "),
                "balance": round(broker.balance, 6),
                "equity": round(broker.balance, 6),
                "open_positions": broker.size(),
            }
        )
        result.order_events.append(
            {
                "action": "CLOSED",
                "time": trade.exit_time.isoformat(sep=" "),
                "order_id": trade.order_id,
                "reason": trade.exit_reason,
                "price": trade.exit_price,
                "gross_pnl": round(trade.gross_pnl, 6),
                "net_pnl": round(trade.net_pnl, 6),
                "ambiguous": trade.ambiguous,
                "entry_candle_exit": trade.entry_candle_exit,
            }
        )
        context = order_contexts.get(trade.order_id, {})
        trade_id = f"{trade.order_id}|{trade.ticket}"
        fill_id = fill_contexts.get((trade.order_id, trade.ticket))
        emit_ledger_event(
            "TRADE_CLOSED",
            occurred_at=trade.exit_time,
            source_system="execution",
            payload=trade.to_dict(),
            candle_id=active_execution_candle_id,
            line_snapshot_ids=context.get("line_snapshot_ids") if isinstance(context.get("line_snapshot_ids"), dict) else None,
            line_ids=context.get("line_ids") if isinstance(context.get("line_ids"), list) else None,
            candidate_id=(str(context.get("candidate_id")) if context.get("candidate_id") is not None else None),
            decision_id=(str(context.get("decision_id")) if context.get("decision_id") is not None else None),
            order_id=trade.order_id,
            fill_id=fill_id,
            trade_id=trade_id,
        )

    def _cancel_all_eod(
        deadline: ScheduledDeadline, event_time: datetime
    ) -> tuple[int, list[dict[str, object]]]:
        """Cancel every pending order and prove it is gone (no price needed)."""
        cancelled = 0
        failures: list[dict[str, object]] = []
        for pending in list(broker.pending_orders()):
            outcome = broker.cancel_order(pending.order_id)
            try:
                still_pending: bool | None = broker.is_pending(pending.order_id)
            except Exception:  # noqa: BLE001 - fail closed
                still_pending = None
            gone = (
                outcome in (CancelOutcome.CANCELLED, CancelOutcome.ALREADY_TERMINAL)
                and still_pending is False
            )
            if gone:
                state.remove_order(pending.order_id)
                order_stats["cancelled_session_close"] += 1
                cancelled += 1
                record_order_event(
                    {
                        "action": "CANCELLED",
                        "time": event_time.isoformat(sep=" "),
                        "order_id": pending.order_id,
                        "reason": "EOD",
                        "session_date": deadline.session_date.isoformat(),
                    }
                )
            else:
                failures.append(
                    {
                        "order_id": pending.order_id,
                        "outcome": outcome.value,
                        "is_pending": still_pending,
                    }
                )
        return cancelled, failures

    def _handle_deadline(deadline: ScheduledDeadline, event_time: datetime) -> None:
        """Flatten, or refuse to continue, at one scheduled deadline."""
        quote = eod_scheduler.quote_for(deadline) if eod_scheduler is not None else None
        max_age = eod_calendar.max_quote_age_seconds if eod_calendar is not None else 0.0
        policy = eod_calendar.stale_quote_policy if eod_calendar is not None else POLICY_ABORT
        age = None
        if quote is not None:
            age = (deadline.deadline_utc - quote.timestamp).total_seconds()
        fresh = quote is not None and age is not None and age <= max_age + 1e-9
        exposure = bool(broker.size() or broker.pending_orders())
        order_stats["eod_events"] += 1
        if deadline.status == STATUS_EARLY_CLOSE:
            order_stats["eod_early"] += 1
        else:
            order_stats["eod_regular"] += 1
        if age is not None:
            eod_quote_ages.append(round(age, 3))

        audit = {
            "session_date": deadline.session_date.isoformat(),
            "deadline_utc": deadline.deadline_utc.isoformat(),
            "calendar_status": deadline.status,
            "quote_timestamp": quote.timestamp.isoformat() if quote else None,
            "quote_age_seconds": age,
            "max_quote_age_seconds": max_age,
            "stale_quote_policy": policy,
            "quote_source": quote.source if quote else None,
        }
        if not exposure:
            order_stats["eod_no_exposure"] += 1
            if not fresh:
                order_stats["eod_data_gap_no_position"] += 1
            record_order_event(
                {
                    "action": "EOD_NO_EXPOSURE",
                    "time": event_time.isoformat(sep=" "),
                    "fresh_quote": fresh,
                    "data_gap": not fresh,
                    **audit,
                }
            )
            eod_scheduler.block(deadline)  # type: ignore[union-attr]
            return

        degraded = (
            not fresh
            and quote is not None
            and broker.size() > 0
            and policy == POLICY_CLOSE_AT_LAST_QUOTE
        )
        if degraded:
            # Manual-backtest policy: a position is still open and the newest
            # price known at or before the deadline is older than the tolerance.
            # The session-flat contract still wins, so the position is
            # liquidated at that already-observed quote and the exit is flagged
            # as degraded instead of aborting the whole replay.  No later price
            # is ever used and the position is never carried over the close.
            order_stats["eod_degraded_exits"] += 1
            degraded_dates.append(deadline.session_date.isoformat())
            fresh = True  # continue into the normal flatten path below

        if not fresh and broker.size() == 0:
            # Case B: no open position. Cancelling an order needs no price, so
            # the gap is recorded, every pending entry is cancelled with
            # confirmation, and the replay continues chronologically.
            cancelled, cancel_failures = _cancel_all_eod(deadline, event_time)
            if cancel_failures:
                details = {
                    "reason": "EOD_CANCEL_FAILED",
                    "time": event_time.isoformat(sep=" "),
                    "order_ids": [item["order_id"] for item in cancel_failures],
                    "orders": cancel_failures,
                    "state": {
                        "pending_order_ids": sorted(o.order_id for o in broker.pending_orders()),
                        "used_lines": sorted(state.used_lines),
                    },
                }
                raise PendingInvalidationFailed(details, result)
            order_stats["eod_data_gap_no_position"] += 1
            record_order_event(
                {
                    "action": "EOD_NO_EXPOSURE",
                    "time": event_time.isoformat(sep=" "),
                    "fresh_quote": False,
                    "data_gap": True,
                    "pending_cancelled": cancelled,
                    **audit,
                }
            )
            eod_scheduler.block(deadline)  # type: ignore[union-attr]
            return

        if not fresh:
            # Case C: an open position cannot be liquidated safely. Cancel what
            # can be cancelled, then stop before any later candle is processed.
            _cancel_all_eod(deadline, event_time)
            order_stats["eod_stale_rejected"] += 1
            order_stats["eod_aborts"] += 1
            details = {
                "reason": "EOD_QUOTE_UNAVAILABLE",
                "time": event_time.isoformat(sep=" "),
                "instrument": settings.instrument,
                **audit,
                "open_position_tickets": [p.ticket for p in broker.open_positions()],
                "order_ids": [o.order_id for o in broker.pending_orders()],
                "last_processed_bar": (
                    last_processed.open_time.isoformat(sep=" ")
                    if last_processed is not None
                    else None
                ),
                "state": {
                    "pending_order_ids": sorted(o.order_id for o in broker.pending_orders()),
                    "open_position_tickets": sorted(p.ticket for p in broker.open_positions()),
                    "used_lines": sorted(state.used_lines),
                },
                "bars_processed": bars_processed,
                "requested_bars": getattr(feed, "total_bars", None),
            }
            record_order_event({"action": "EOD_QUOTE_UNAVAILABLE", **audit})
            raise EODQuoteUnavailable(details, result)

        cancelled, cancel_failures = _cancel_all_eod(deadline, event_time)
        if cancel_failures:
            details = {
                "reason": "EOD_CANCEL_FAILED",
                "time": event_time.isoformat(sep=" "),
                "order_ids": [item["order_id"] for item in cancel_failures],
                "orders": cancel_failures,
                "state": {
                    "pending_order_ids": sorted(o.order_id for o in broker.pending_orders()),
                    "open_position_tickets": sorted(p.ticket for p in broker.open_positions()),
                    "used_lines": sorted(state.used_lines),
                },
                "bars_processed": bars_processed,
                "requested_bars": getattr(feed, "total_bars", None),
            }
            raise PendingInvalidationFailed(details, result)

        # 2) close every position at the deadline's real quote side.
        exit_reason = (
            EXIT_EOD_EARLY_CLOSE
            if deadline.status == STATUS_EARLY_CLOSE
            else EXIT_EOD_SESSION_CLOSE
        )
        exit_time = deadline.deadline_utc.replace(tzinfo=None)
        closed = 0
        assert quote is not None
        for position in broker.open_positions():
            trade = broker.close_position(
                position.ticket,
                quote.bid,
                exit_time,
                exit_reason,
                open_quotes=(quote.bid, quote.ask),
            )
            if trade is not None:
                record_trade(trade)
                closed += 1
        state.open_positions = {}
        state.pending_orders = {o.order_id: o for o in broker.pending_orders()}

        # 3) verify the flat contract before the replay continues.
        if broker.size() or broker.pending_orders():
            details = {
                "reason": "EOD_FLAT_INCOMPLETE",
                "time": event_time.isoformat(sep=" "),
                "open_position_tickets": [p.ticket for p in broker.open_positions()],
                "order_ids": [o.order_id for o in broker.pending_orders()],
                **audit,
            }
            record_order_event({"action": "EOD_FLAT_INCOMPLETE", **audit})
            raise EODFlatIncomplete(details, result)

        order_stats["session_flat_events"] += 1
        order_stats["session_flat_positions_closed"] += closed
        order_stats["eod_positions_closed"] += closed
        order_stats["eod_pending_cancelled"] += cancelled
        record_order_event(
            {
                "action": "SESSION_FLAT",
                "time": event_time.isoformat(sep=" "),
                "timezone": deadline.timezone,
                "close_local": deadline.close_local.isoformat(),
                "flat_buffer_minutes": deadline.buffer_minutes,
                "pending_cancelled": cancelled,
                "positions_closed": closed,
                "exit_basis": "bid_for_buys_ask_for_sells",
                "fresh_quote": not degraded,
                "degraded_exit": degraded,
                "calendar_source": deadline.source,
                "calendar_confirmed": deadline.confirmed,
                "open_positions_after": broker.size(),
                "pending_orders_after": len(broker.pending_orders()),
                **audit,
            }
        )
        eod_scheduler.block(deadline)  # type: ignore[union-attr]

    def _sibling_orders(filled: PendingOrder) -> list[PendingOrder]:
        if filled.kind != CandidateKind.CONFLUENCE.value:
            return []
        siblings: list[PendingOrder] = []
        for candidate in broker.pending_orders():
            if (
                candidate.order_id != filled.order_id
                and candidate.cycle_id == filled.cycle_id
                and candidate.side == filled.side
                and candidate.kind == CandidateKind.CONFLUENCE.value
                and candidate.monthly_level_id == filled.monthly_level_id
                and candidate.weekly_level_id == filled.weekly_level_id
            ):
                siblings.append(candidate)
        return siblings

    for event in data_system.events():
        if isinstance(event, BarOpenEvent):
            when = event.open_time
            active_execution_candle_id = (
                f"{settings.instrument}|{settings.data.base_timeframe}|{when.isoformat(sep=' ')}"
            )
            if end is not None and when > end:
                break

            # DATA PHASE: publish completed native Monthly/Weekly candle
            # events first. The independent Line System receives those candle
            # records and derives numeric levels from them; it does not read
            # CSV files. Legacy in-memory aggregation remains an explicit
            # compatibility path only.
            native_candle_events = data_system.advance_native_periods(when)
            if native_candle_events:
                for native_event in native_candle_events:
                    native_candle = native_event.candle
                    native_period = (
                        native_event.timeframe.value,
                        native_candle.open_time.strftime("%Y-%m-%d %H:%M:%S"),
                    )
                    candle_id = f"{settings.instrument}|{native_period[0]}|{native_period[1]}"
                    emit_ledger_event(
                        "NATIVE_PERIOD_CANDLE_PUBLISHED",
                        occurred_at=native_event.available_at,
                        source_system="data",
                        candle_id=candle_id,
                        payload={
                            "timeframe": native_event.timeframe.value,
                            "period_open_time": native_candle.open_time.isoformat(sep=" "),
                            "available_at": native_event.available_at.isoformat(sep=" "),
                            "source_path": native_event.source_path,
                            "source_sha256": native_event.source_sha256,
                            "ohlc_bid_ask": native_candle.to_dict(),
                        },
                    )
                    period_levels.consume((native_event,))
                    line_book = period_levels.line_book()
                    snapshot = (
                        line_book.monthly if native_event.timeframe is Timeframe.MONTHLY
                        else line_book.weekly
                    )
                    if snapshot is not None and hasattr(snapshot, "to_dict"):
                        emit_ledger_event(
                            "NUMERIC_LINE_SNAPSHOT_PUBLISHED",
                            occurred_at=native_event.available_at,
                            source_system="line_generation",
                            candle_id=candle_id,
                            line_snapshot_ids=line_book.snapshot_ids(),
                            line_ids=[line.line_id for line in snapshot.lines],
                            payload=snapshot.to_dict(),
                        )
            elif data_system.native_period_source is None:
                period_levels.advance_to(when)

            if start is not None and when < start:
                warmup_bars += 1
                continue

            if first_traded is None:
                first_traded = when
                emit_ledger_event(
                    "WARMUP_COMPLETED",
                    occurred_at=when,
                    source_system="data",
                    candle_id=active_execution_candle_id,
                    payload={"warmup_bars": warmup_bars, "requested_start": start.isoformat(sep=" ") if start else None},
                )
                result.start = when.isoformat(sep=" ")
                result.warnings = tuple(
                    _cost_warnings(settings, real_mode=event.is_bid_ask)
                )
                result.equity_curve.append(
                    {
                        "time": when.isoformat(sep=" "),
                        "balance": round(initial_balance, 6),
                        "equity": round(initial_balance, 6),
                        "open_positions": 0,
                    }
                )

            # Accrue any rollover crossed since the previous replay timestamp.
            # With the default hypothetical daily-flat profile, positions are
            # closed before the rollover and therefore incur no overnight swap.
            broker.accrue_swap(when)

            if eod_scheduler is not None:
                if event.is_bid_ask:
                    bid_open, ask_open = event.bid_open, event.ask_open
                else:
                    bid_open = broker._bid(event.bid_open)
                    ask_open = broker._ask(event.bid_open)
                eod_scheduler.observe(
                    when,
                    bid_open,
                    ask_open,
                    source="bar_open",
                    candle_open=when,
                    real_bid_ask=event.is_bid_ask,
                )
                for deadline in eod_scheduler.due(when):
                    _handle_deadline(deadline, when)
                # No candidate or order may be created in the pre-close buffer
                # or in the closed window before the next session reopens.
                if eod_scheduler.entry_blocked(when):
                    continue
            monthly, weekly = period_levels.level_sets()
            if monthly is not None and weekly is not None:
                pair = (monthly.period, weekly.period)
                if pair != current_pair:
                    current_pair = pair
                    # PHASE A: only the open price and closed-period levels.
                    decision = strategy.evaluate(
                        period_levels.line_book(),
                        when,
                        state,
                        market_price=event.open_price,
                    )
                    cycle = decision.cycle
                    result.cycles.append(decision.to_dict())
                    decision_id = f"DECISION|{cycle.cycle_id or when.isoformat(sep=' ')}"
                    line_snapshot_ids = {
                        "monthly": decision.monthly_snapshot_id,
                        "weekly": decision.weekly_snapshot_id,
                    }
                    active_line_book = period_levels.line_book()
                    decision_line_ids = [
                        line.level_id
                        for levels in (active_line_book.monthly_levels, active_line_book.weekly_levels)
                        if levels is not None
                        for line in levels.levels
                    ]
                    emit_ledger_event(
                        "STRATEGY_DECISION_CREATED",
                        occurred_at=when,
                        source_system="trading",
                        candle_id=active_execution_candle_id,
                        line_snapshot_ids=line_snapshot_ids,
                        line_ids=decision_line_ids,
                        decision_id=decision_id,
                        payload={
                            "cycle_id": cycle.cycle_id,
                            "market_price": event.open_price,
                            "candidate_count": len(cycle.evaluations),
                            "accepted_candidates": sum(1 for item in cycle.evaluations if item.eligible),
                            "rejected_candidates": sum(1 for item in cycle.evaluations if not item.eligible),
                            "blocked_reasons": [reason.value for reason in cycle.blocked_reasons],
                            "missing_settings": list(cycle.missing_settings),
                            "refresh": cycle.refresh.to_dict() if cycle.refresh else None,
                        },
                    )
                    for evaluation in cycle.evaluations:
                        candidate = evaluation.candidate
                        candidate_id = f"{decision_id}|{candidate.key}"
                        candidate_contexts[candidate.key] = {
                            "candidate_id": candidate_id,
                            "decision_id": decision_id,
                            "line_snapshot_ids": line_snapshot_ids,
                            "line_ids": [
                                level.level_id
                                for level in (candidate.monthly, candidate.weekly)
                                if level is not None
                            ],
                            "decision_candle_id": active_execution_candle_id,
                        }
                        emit_ledger_event(
                            "CANDIDATE_EVALUATED",
                            occurred_at=when,
                            source_system="trading",
                            candle_id=active_execution_candle_id,
                            line_snapshot_ids=line_snapshot_ids,
                            line_ids=[
                                level.level_id
                                for level in (candidate.monthly, candidate.weekly)
                                if level is not None
                            ],
                            candidate_id=candidate_id,
                            decision_id=decision_id,
                            payload={
                                "candidate": candidate.to_dict(),
                                "eligible": evaluation.eligible,
                                "rule_reason": evaluation.rule_reason.value,
                                "blockers": [blocker.value for blocker in evaluation.blockers],
                                "reference_price": evaluation.reference_price,
                                "detail": evaluation.detail,
                                "market_price": event.open_price,
                            },
                        )
                    for order_intent in decision.order_intents:
                        candidate_context = candidate_contexts.get(order_intent.candidate_key, {})
                        emit_ledger_event(
                            "ORDER_INTENT_CREATED",
                            occurred_at=when,
                            source_system="trading",
                            candle_id=active_execution_candle_id,
                            line_snapshot_ids=line_snapshot_ids,
                            line_ids=candidate_context.get("line_ids") if isinstance(candidate_context.get("line_ids"), list) else None,
                            candidate_id=(str(candidate_context.get("candidate_id")) if candidate_context.get("candidate_id") is not None else None),
                            decision_id=decision_id,
                            order_id=order_intent.order_id,
                            payload=order_intent.to_dict(),
                        )

                    order_by_candidate: dict[str, dict[str, object]] = {}

                    cancel_failed = False
                    cancel_failed_ids: list[str] = []
                    cancel_failures: list[dict[str, object]] = []
                    positions_closed = True
                    if cycle.refresh is not None:
                        for order_id in cycle.refresh.cancelled_order_ids:
                            outcome = broker.cancel_order(order_id)
                            # The cancel return value alone never proves an order
                            # is gone: re-read the broker's own view, and treat
                            # any unreadable state as a failure (fail closed).
                            try:
                                still_pending: bool | None = broker.is_pending(
                                    order_id
                                )
                                check_note: str | None = None
                            except Exception as exc:  # noqa: BLE001 - fail closed
                                still_pending = None
                                check_note = (
                                    f"is_pending() could not confirm the order: "
                                    f"{type(exc).__name__}: {exc}"
                                )
                            confirmed_gone = (
                                outcome
                                in (
                                    CancelOutcome.CANCELLED,
                                    CancelOutcome.ALREADY_TERMINAL,
                                )
                                and still_pending is False
                            )
                            if confirmed_gone:
                                if outcome is CancelOutcome.CANCELLED:
                                    order_stats["cancelled_refresh"] += 1
                                    reason_name = "CYCLE_REFRESH"
                                else:
                                    # Provably gone (already cancelled, filled or
                                    # closed): reflect reality, not a failure.
                                    reason_name = "ALREADY_TERMINAL"
                                # Only a confirmed cancel is removed from the
                                # operational state, so state never shows a stale
                                # order as gone merely because it was asked to go.
                                state.remove_order(order_id)
                                record_order_event(
                                    {
                                        "action": "CANCELLED",
                                        "time": when.isoformat(sep=" "),
                                        "order_id": order_id,
                                        "reason": reason_name,
                                    }
                                )
                                continue
                            cancel_failed = True
                            cancel_failed_ids.append(order_id)
                            if check_note is not None:
                                detail = check_note
                            elif outcome is CancelOutcome.STILL_PENDING:
                                detail = (
                                    "the broker still lists the order as pending"
                                )
                            elif outcome is CancelOutcome.UNKNOWN:
                                detail = (
                                    "the broker does not know the order's final "
                                    "state, so it cannot be confirmed gone"
                                )
                            elif still_pending:
                                detail = (
                                    f"cancel_order reported {outcome.value} but the "
                                    "order is still pending at the broker"
                                )
                            else:
                                detail = (
                                    "cancel_order could not confirm the order was "
                                    "gone; the result and the broker disagree"
                                )
                            failure = {
                                "order_id": order_id,
                                "outcome": outcome.value,
                                "is_pending": still_pending,
                                "confirmed_gone": False,
                                "detail": detail,
                            }
                            cancel_failures.append(failure)
                            record_order_event(
                                {
                                    "action": "CANCEL_FAILED",
                                    "time": when.isoformat(sep=" "),
                                    "order_id": order_id,
                                    "outcome": outcome.value,
                                    "is_pending": still_pending,
                                    "detail": detail,
                                }
                            )
                        if cancel_failed:
                            # Fail fast: keep the audit, keep the previous
                            # cycle's operational state (no position closing, no
                            # reset, no new orders) and stop the replay before
                            # this bar is executed, so a stale pending order can
                            # never fill.
                            cycle_record = result.cycles[-1]
                            blocked = list(
                                cycle_record.get("blocked_reasons") or []
                            )
                            if ReasonCode.REFRESH_CANCEL_FAILED.value not in blocked:
                                blocked.append(ReasonCode.REFRESH_CANCEL_FAILED.value)
                            cycle_record["blocked_reasons"] = blocked
                            cycle_record["refresh_failure"] = {
                                "reason": ReasonCode.REFRESH_CANCEL_FAILED.value,
                                "order_ids": sorted(cancel_failed_ids),
                                "orders": cancel_failures,
                            }
                            record_order_event(
                                {
                                    "action": "REFRESH_BLOCKED",
                                    "time": when.isoformat(sep=" "),
                                    "reason": ReasonCode.REFRESH_CANCEL_FAILED.value,
                                    "order_ids": sorted(cancel_failed_ids),
                                    "orders": cancel_failures,
                                    "cycle_id": cycle.cycle_id,
                                    "previous_cycle_id": cycle.refresh.previous_cycle_id,
                                }
                            )
                            result.warnings = result.warnings + (
                                "A level refresh was blocked because these pending "
                                "orders could not be confirmed cancelled: "
                                + ", ".join(sorted(cancel_failed_ids))
                                + ". The replay was stopped; the previous cycle "
                                "remains active.",
                            )
                            details: dict[str, object] = {
                                "reason": ReasonCode.REFRESH_CANCEL_FAILED.value,
                                "time": when.isoformat(sep=" "),
                                "cycle_id": cycle.cycle_id,
                                "previous_cycle_id": cycle.refresh.previous_cycle_id,
                                "order_ids": sorted(cancel_failed_ids),
                                "orders": cancel_failures,
                                "state": {
                                    "cycle_id": state.cycle_id,
                                    "monthly_period": state.monthly_period,
                                    "weekly_period": state.weekly_period,
                                    "pending_order_ids": sorted(state.pending_orders),
                                    "open_position_tickets": sorted(
                                        state.open_positions
                                    ),
                                    "used_lines": sorted(state.used_lines),
                                },
                                "requested_bars": getattr(feed, "total_bars", None),
                                "bars_processed": bars_processed,
                                "warmup_bars": warmup_bars,
                                "last_processed_bar": (
                                    last_processed.open_time.isoformat(sep=" ")
                                    if last_processed is not None
                                    else None
                                ),
                            }
                            raise RefreshCancelFailed(details, result)
                        else:
                            for ticket in cycle.refresh.close_position_tickets:
                                trade = broker.close_position(
                                    ticket,
                                    event.open_price,
                                    when,
                                    "CYCLE_REFRESH",
                                    price_basis=ExitPriceBasis.OPEN,
                                    open_quotes=(
                                        (event.bid_open, event.ask_open)
                                        if event.is_bid_ask
                                        else None
                                    ),
                                )
                                if trade is not None:
                                    record_trade(trade)
                                elif ticket in {
                                    p.ticket for p in broker.open_positions()
                                }:
                                    positions_closed = False

                    advanced = strategy.record_decision(
                        state,
                        decision,
                        positions_closed=positions_closed,
                        cancel_failed=cancel_failed,
                    )
                    if advanced and cycle.order_plan is not None:
                        for order in decision.order_intents:
                            candidate_context = candidate_contexts.get(order.candidate_key, {})
                            order_contexts[order.order_id] = {
                                **candidate_context,
                                "decision_id": decision_id,
                                "line_snapshot_ids": line_snapshot_ids,
                            }
                            broker.place_limit_order(order)
                            state.broker_orders[order.order_id] = order.order_id
                            order_stats["placed"] += 1
                            order_by_candidate[order.candidate_key] = {
                                "order_id": order.order_id,
                                "side": order.side,
                                "entry_price": order.entry_price,
                                "stop_loss": order.stop_loss,
                                "take_profit": order.take_profit,
                                "reference_price": order.reference_price,
                            }
                            record_order_event(
                                {
                                    "action": "PLACED",
                                    "time": when.isoformat(sep=" "),
                                    "order_id": order.order_id,
                                    "side": order.side,
                                    "price": order.entry_price,
                                    "stop_loss": order.stop_loss,
                                    "take_profit": order.take_profit,
                                    "kind": order.kind,
                                    "reference_price": order.reference_price,
                                    "market_price": event.open_price,
                                }
                            )

                    if not advanced:
                        for order_intent in decision.order_intents:
                            candidate_context = candidate_contexts.get(order_intent.candidate_key, {})
                            emit_ledger_event(
                                "ORDER_INTENT_NOT_PLACED",
                                occurred_at=when,
                                source_system="trading",
                                candle_id=active_execution_candle_id,
                                line_snapshot_ids=line_snapshot_ids,
                                line_ids=candidate_context.get("line_ids") if isinstance(candidate_context.get("line_ids"), list) else None,
                                candidate_id=(str(candidate_context.get("candidate_id")) if candidate_context.get("candidate_id") is not None else None),
                                decision_id=decision_id,
                                order_id=order_intent.order_id,
                                payload={"reason": "cycle_not_advanced", "cycle_id": cycle.cycle_id},
                            )

                    for evaluation in cycle.evaluations:
                        record = {
                            "as_of": when.isoformat(sep=" "),
                            "market_price": event.open_price,
                            "cycle_id": cycle.cycle_id,
                            **evaluation.to_dict(),
                        }
                        order = order_by_candidate.get(evaluation.candidate.key)
                        record["ordered"] = order is not None
                        record["order"] = order
                        result.evaluations.append(record)
            continue

        # -- PHASE B / C: the interval is over, its completed candle is known --
        bar = event.candle
        if start is not None and bar.open_time < start:
            period_levels.add(bar)
            continue

        _accounted_fills: set[str] = set()

        def _on_fill(fill: Fill, order: PendingOrder) -> None:
            # Immediate confirmed-fill accounting: record the fill and consume
            # its directional credits BEFORE sibling invalidation, so a later
            # cancellation failure can never undo or skip accounting.
            if fill.order_id not in _accounted_fills:
                _accounted_fills.add(fill.order_id)
                order_stats["filled"] += 1
                state.remove_order(fill.order_id)
                _consume_line_credits(state, order, settings)
                record_order_event({"action": "FILLED", **fill.to_dict()})
            # Invalidate any already-pending sibling from the same confluence
            # zone and direction before another one can fill.
            for sibling in _sibling_orders(order):
                outcome = broker.cancel_order(sibling.order_id)
                try:
                    still_pending: bool | None = broker.is_pending(sibling.order_id)
                except Exception:  # noqa: BLE001 - fail closed
                    still_pending = None
                confirmed_gone = (
                    outcome
                    in (CancelOutcome.CANCELLED, CancelOutcome.ALREADY_TERMINAL)
                    and still_pending is False
                )
                if confirmed_gone:
                    state.remove_order(sibling.order_id)
                    record_order_event(
                        {
                            "action": "CANCELLED",
                            "time": bar.open_time.isoformat(sep=" "),
                            "order_id": sibling.order_id,
                            "reason": "SIBLING_INVALIDATED",
                        }
                    )
                    continue
                # Fail fast: uncertain cancellation means a stale order may
                # still fill.
                detail = (
                    "the broker does not know the order's final state"
                    if outcome is CancelOutcome.UNKNOWN
                    else "the broker still lists the order as pending"
                )
                record_order_event(
                    {
                        "action": "CANCEL_FAILED",
                        "time": bar.open_time.isoformat(sep=" "),
                        "order_id": sibling.order_id,
                        "outcome": outcome.value,
                        "is_pending": still_pending,
                        "detail": detail,
                    }
                )
                details: dict[str, object] = {
                    "reason": "PENDING_INVALIDATION_FAILED",
                    "time": bar.open_time.isoformat(sep=" "),
                    "order_ids": [sibling.order_id],
                    "cycle_id": order.cycle_id,
                    "monthly_level_id": order.monthly_level_id,
                    "weekly_level_id": order.weekly_level_id,
                    "side": order.side,
                    "state": {
                        "cycle_id": state.cycle_id,
                        "monthly_period": state.monthly_period,
                        "weekly_period": state.weekly_period,
                        "pending_order_ids": sorted(
                            o.order_id for o in broker.pending_orders()
                        ),
                        "open_position_tickets": sorted(
                            p.ticket for p in broker.open_positions()
                        ),
                        "used_lines": sorted(state.used_lines),
                    },
                    "requested_bars": getattr(feed, "total_bars", None),
                    "bars_processed": bars_processed,
                    "warmup_bars": warmup_bars,
                    "last_processed_bar": (
                        last_processed.open_time.isoformat(sep=" ")
                        if last_processed is not None
                        else None
                    ),
                }
                raise PendingInvalidationFailed(details, result)

        try:
            if "fill_observer" in inspect.signature(broker.process_bar).parameters:
                events = broker.process_bar(bar, fill_observer=_on_fill)
            else:
                events = broker.process_bar(bar)
        except PendingInvalidationFailed:
            state.pending_orders = {
                o.order_id: o for o in broker.pending_orders()
            }
            state.open_positions = {
                p.ticket: p for p in broker.open_positions()
            }
            raise
        for fill in events.fills:
            if fill.order_id in _accounted_fills:
                continue
            order_stats["filled"] += 1
            pending_order = state.pending_orders.get(fill.order_id)
            state.remove_order(fill.order_id)
            if pending_order is not None:
                _consume_line_credits(state, pending_order, settings)
            record_order_event({"action": "FILLED", **fill.to_dict()})
        for trade in events.exits:
            record_trade(trade)

        state.pending_orders = {
            order.order_id: order for order in broker.pending_orders()
        }
        state.open_positions = {
            position.ticket: position for position in broker.open_positions()
        }

        if eod_scheduler is not None:
            if isinstance(bar, BidAskCandle):
                bid_close, ask_close = bar.bid_close, bar.ask_close
                real = True
            else:
                bid_close, ask_close = broker._bid(bar.close), broker._ask(bar.close)
                real = False
            eod_scheduler.observe(
                event.close_time,
                bid_close,
                ask_close,
                source="bar_close",
                candle_open=bar.open_time,
                real_bid_ask=real,
            )
            for deadline in eod_scheduler.due(event.close_time):
                _handle_deadline(deadline, event.close_time)

        if broker.size():
            result.equity_curve.append(
                {
                    "time": bar.open_time.isoformat(sep=" "),
                    "balance": round(broker.balance, 6),
                    "equity": round(broker.equity(bar), 6),
                    "open_positions": broker.size(),
                }
            )

        # PHASE C: only now may the completed candle join the period buckets.
        period_levels.add(bar)
        bars_processed += 1
        last_processed = bar

    if last_processed is None:
        raise BacktestError("no candles in the requested range")

    result.end = last_processed.open_time.isoformat(sep=" ")

    # Flatten at the end of the data and cancel anything still pending.
    last = last_processed
    for order in broker.pending_orders():
        broker.cancel_order(order.order_id)
        state.remove_order(order.order_id)
        order_stats["cancelled_end_of_data"] += 1
        record_order_event(
            {
                "action": "CANCELLED",
                "time": last.open_time.isoformat(sep=" "),
                "order_id": order.order_id,
                "reason": "END_OF_DATA",
            }
        )
    for trade in broker.close_all(
        last.close,
        last.open_time,
        "END_OF_DATA",
        candle=last,
        price_basis=ExitPriceBasis.CLOSE,
    ):
        record_trade(trade)

    result.ambiguous_details = list(broker.ambiguous_details)
    result.bars = bars_processed

    accepted = sum(1 for record in result.evaluations if record["eligible"])
    rule_counts = Counter(str(record["rule_reason"]) for record in result.evaluations)
    blocker_counts = Counter(
        blocker
        for record in result.evaluations
        for blocker in record.get("blockers", [])  # type: ignore[union-attr]
    )
    ordered = sum(1 for record in result.evaluations if record.get("ordered"))
    years = max(
        (
            (last.open_time - datetime.fromisoformat(result.start)).days / 365.25
            if result.start
            else 0.0
        ),
        1e-9,
    )

    same_bar_trades = [
        trade for trade in result.trades
        if trade.entry_time == trade.exit_time and trade.exit_reason != "END_OF_DATA"
    ]
    extra: dict[str, object] = {
        "cycles": len(result.cycles),
        "candidates": {
            "total": len(result.evaluations),
            "accepted": accepted,
            "rejected": len(result.evaluations) - accepted,
            "ordered": ordered,
            "by_rule_reason": dict(sorted(rule_counts.items())),
            "by_blocker": dict(sorted(blocker_counts.items())),
        },
        "orders": dict(order_stats),
        "exits_by_reason": dict(sorted(exit_reasons.items())),
        "ambiguous_executions": broker.ambiguous_executions,
        "ambiguous_rate": (
            round(broker.ambiguous_executions / len(result.trades), 4)
            if result.trades
            else None
        ),
        "gap_fills": broker.gap_fills,
        "bars": bars_processed,
        "warmup_bars": warmup_bars,
        "years": round(years, 4),
        "trades_per_year": (
            round(len(result.trades) / years, 3) if years else None
        ),
        "same_bar_policy": settings.backtest.same_bar_policy,
        "entry_candle_policy": "conservative_no_entry_candle_tp",
        "input_price_series": settings.backtest.input_price_series,
        "cost_model": {
            "spread_price_fallback": settings.costs.spread_price,
            "spread_pips_fallback": (
                round(settings.costs.spread_price / 0.10, 4)
                if settings.costs.spread_price is not None
                else None
            ),
            "spread_application": (
                "embedded_in_bid_ask_quotes_no_additional_charge"
                if broker._data_kind == "bidask"
                else "single_price_reconstruction_using_fallback"
                if broker._data_kind == "single"
                else "not_observed"
            ),
            "commission_per_lot_round_turn": settings.costs.commission_per_lot,
            "slippage_price_per_market_exit": settings.costs.slippage_price,
            "swap_long_per_lot_per_night": settings.costs.swap_long_per_lot_per_night,
            "swap_short_per_lot_per_night": settings.costs.swap_short_per_lot_per_night,
            "swap_legacy_symmetric": settings.costs.swap_per_lot_per_night,
            "swap": ("modelled" if settings.costs.modelled()["swap"] else "unmodelled"),
            "rollover": {
                "time": settings.execution.rollover_time,
                "timezone": settings.execution.rollover_timezone,
                "days": list(settings.execution.rollover_days),
                "triple_swap_weekday": settings.execution.triple_swap_weekday,
                "triple_swap_multiplier": settings.execution.triple_swap_multiplier,
                "swap_is_charged_only_when_position_existed_before_rollover": True,
            },
            "session_close": {
                "enabled": settings.execution.eod_close_enabled,
                "timezone": settings.execution.broker_server_timezone,
                "close_time": settings.execution.broker_server_close_time,
                "open_time": settings.execution.eod_session_open_time,
                "buffer_minutes": settings.execution.eod_close_buffer_minutes,
                "close_days": list(settings.execution.eod_close_days),
                "max_quote_age_seconds": settings.execution.eod_max_quote_age_seconds,
                "stale_quote_policy": (
                    eod_calendar.stale_quote_policy if eod_calendar is not None else None
                ),
                "degraded_exits": order_stats["eod_degraded_exits"],
                "degraded_exit_dates": sorted(set(degraded_dates)),
                "calendar_fingerprint": (
                    eod_calendar.fingerprint() if eod_calendar is not None else None
                ),
                "calendar": (
                    eod_calendar.describe() if eod_calendar is not None else None
                ),
                "flat_events": order_stats["session_flat_events"],
                "positions_closed": order_stats["session_flat_positions_closed"],
                "pending_cancelled": order_stats["cancelled_session_close"],
                "eod_events": order_stats["eod_events"],
                "regular_closes": order_stats["eod_regular"],
                "early_closes": order_stats["eod_early"],
                "events_without_exposure": order_stats["eod_no_exposure"],
                "data_gaps_without_position": order_stats["eod_data_gap_no_position"],
                "stale_quotes_rejected": order_stats["eod_stale_rejected"],
                "eod_aborts": order_stats["eod_aborts"],
                "quote_age_seconds": {
                    "samples": len(eod_quote_ages),
                    "max": max(eod_quote_ages) if eod_quote_ages else None,
                    "non_zero": sum(1 for value in eod_quote_ages if value > 0),
                },
                "profile_note": settings.backtest.overnight_rule_reason,
            },
            "account_assumptions": {
                "currency": settings.account.currency,
                "initial_balance": settings.account.initial_balance,
                "contract_size_oz_per_lot": settings.account.contract_size,
                "leverage_informational_only": settings.account.leverage,
                "margin_simulation": "not_implemented",
            },
        },
        "replay": {
            "mode": "streaming",
            "periods": period_levels.to_dict(),
            "levels_available_from_warmup": (
                period_levels.monthly is not None and period_levels.weekly is not None
            ),
            "warmup_bars": warmup_bars,
        },
        "same_bar": {
            "entry_candle_closes": len(same_bar_trades),
            "entry_candle_sl_exits": sum(
                1 for trade in same_bar_trades if trade.exit_reason == "STOP_LOSS"
            ),
            "tp_touches_not_credited": broker.entry_candle_tp_ignored,
            "positions_deferred_to_next_candle": broker.entry_candle_deferred,
            "later_candle_exits": len(result.trades) - len(same_bar_trades),
        },
    }
    result.metrics = compute_metrics(
        result.trades, initial_balance, result.equity_curve, extra=extra
    )
    # Analysis is deliberately post-execution and read-only. Its output is a
    # report artifact; no value is fed back to Strategy or Execution.
    result.trade_analysis = runtime.analysis.analyze(
        result.trades, result.order_events
    ).to_dict()
    # Persist final system state/provenance, not the zero-count composition
    # snapshot captured before replay began.
    result.data_sources["systems"]["data"] = data_system.to_dict()
    result.data_sources["systems"]["levels"] = period_levels.to_dict()

    warnings = list(result.warnings)
    warnings.extend(settings.deprecation_warnings())
    if result.missing_settings:
        warnings.extend(
            [
                "Unresolved settings blocked execution for this run: "
                + ", ".join(result.missing_settings),
                "These figures are not a strategy performance estimate.",
            ]
        )
    if any(trade.exit_reason == "END_OF_DATA" for trade in result.trades):
        warnings.append(
            "Positions still open at the end of the data were closed at the last close."
        )
    if exit_reasons.get("CYCLE_REFRESH"):
        warnings.append(
            "Positions were closed at a level refresh (the only implemented policy)."
        )
    if broker.ambiguous_executions:
        warnings.append(
            f"{broker.ambiguous_executions} execution(s) were ambiguous within a "
            "single bar and were resolved conservatively as stop-loss first."
        )
    if broker.entry_candle_tp_ignored:
        warnings.append(
            f"{broker.entry_candle_tp_ignored} take-profit touch(es) happened inside "
            "the candle that opened the position and were deliberately NOT credited: "
            "M15 OHLC cannot prove the target was reached after the fill."
        )
    if warmup_bars:
        warnings.append(
            f"{warmup_bars} bar(s) before the requested start were consumed only to "
            "build completed Monthly/Weekly levels; they did not trade."
        )
    if not settings.costs.complete():
        warnings.append(
            "Cost model incomplete: results are cost-assumption-based, not a "
            "broker-verified net result."
        )
    if eod_calendar is not None:
        warnings.extend(eod_calendar.warnings())
    if order_stats["eod_degraded_exits"]:
        warnings.append(
            f"{order_stats['eod_degraded_exits']} end-of-session exit(s) used a quote "
            f"older than the {eod_calendar.max_quote_age_seconds:g}s tolerance "
            "(policy 'close_at_last_quote'): those exits are manual-backtest "
            "approximations, not exact deadline fills. Sessions: "
            + ", ".join(sorted(set(degraded_dates)))
        )
    result.warnings = tuple(warnings)

    broken = [
        key
        for key, value in result.metrics["reconciliation"].items()  # type: ignore[union-attr]
        if key != "all_checks_pass" and not value
    ]
    if broken:
        raise BacktestError(f"trade log does not reconcile: {broken}")
    emit_ledger_event(
        "REPLAY_COMPLETED",
        occurred_at=last_processed.open_time + timedelta(minutes=15),
        source_system="backtest",
        payload={
            "bars": result.bars,
            "warmup_bars": warmup_bars,
            "cycles": len(result.cycles),
            "evaluations": len(result.evaluations),
            "orders_placed": order_stats["placed"],
            "fills": order_stats["filled"],
            "closed_trades": len(result.trades),
            "net_profit": result.metrics.get("net_profit"),
            "reconciliation_passed": True,
        },
    )
    return result


def run_simulation(
    candles: Sequence[Candle] | ReplayFeed,
    settings: Settings,
    *,
    start: datetime | None = None,
    end: datetime | None = None,
    prepared: PreparedData | None = None,
    all_candles: Sequence[Candle] | None = None,
    label: str = "",
    event_sink: object | None = None,
) -> BacktestResult:
    """Run one replay over a feed or an explicit candle sequence.

    ``candles`` is either a pre-built replay feed - what every production path
    supplies (CLI ``backtest``, CLI ``paper``, Web UI runner) - or a sequence of
    candles, which is wrapped in :class:`MemoryReplayFeed` for unit tests and
    inspection tools.  The engine code path is identical either way.

    ``prepared`` and ``all_candles`` are accepted for backward compatibility
    and ignored. Production Monthly/Weekly levels are loaded from independent
    native 1M/1W files and released only after each source period closes.
    """
    if not hasattr(candles, "events"):
        # One run executes one quote type: mixing single-price and Bid/Ask
        # candles in one data set is rejected before the replay starts.
        kinds = {isinstance(candle, BidAskCandle) for candle in candles}
        if len(kinds) > 1:
            raise BacktestError(
                "mixed Candle and BidAskCandle input is not supported in one run; "
                "use one quote type per data set"
            )
    feed: ReplayFeed = (
        candles
        if hasattr(candles, "events")
        else MemoryReplayFeed(candles, instrument=settings.instrument)
    )
    return run_replay(
        feed, settings, start=start, end=end, label=label, event_sink=event_sink
    )


def evaluate_once(candles: Iterable[Candle], settings: Settings) -> BacktestResult:
    """Convenience wrapper: run the replay and return its result."""
    return run_simulation(list(candles), settings)


TRADE_CSV_COLUMNS = [
    "trade_number",
    "cycle_id",
    "order_id",
    "candidate_key",
    "kind",
    "side",
    "lot_size",
    "monthly_level_id",
    "weekly_level_id",
    "reference_price",
    "entry_time",
    "entry_price",
    "stop_loss",
    "take_profit",
    "exit_time",
    "exit_price",
    "exit_reason",
    "gross_pnl",
    "spread_cost",
    "commission",
    "slippage_cost",
    "swap_cost",
    "costs",
    "net_pnl",
    "outcome",
    "ambiguous",
    "entry_candle_exit",
    "duration_seconds",
]

EQUITY_CSV_COLUMNS = ["time", "balance", "equity", "drawdown", "drawdown_percent", "open_positions"]


def _open_new_report_text(path: str | Path):
    """Open a new report artifact without overwriting historical evidence."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o666)
    return target, os.fdopen(fd, "w", encoding="utf-8", newline="")


def write_trades_csv(trades: Sequence[ClosedTrade], path: str | Path) -> Path:
    target, handle = _open_new_report_text(path)
    try:
        with handle:
            writer = csv.DictWriter(handle, fieldnames=TRADE_CSV_COLUMNS)
            writer.writeheader()
            for index, trade in enumerate(trades, start=1):
                record = trade.to_dict()
                record["trade_number"] = index
                row = {}
                for column in TRADE_CSV_COLUMNS:
                    value = record.get(column)
                    if isinstance(value, float):
                        value = f"{value:.6f}"
                    row[column] = value
                writer.writerow(row)
            handle.flush()
            os.fsync(handle.fileno())
    except BaseException:
        try:
            target.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    return target


def write_equity_csv(curve: Sequence[dict[str, object]], path: str | Path) -> Path:
    target, handle = _open_new_report_text(path)
    try:
        with handle:
            peak = 0.0
            writer = csv.DictWriter(handle, fieldnames=EQUITY_CSV_COLUMNS)
            writer.writeheader()
            for point in curve:
                equity = float(point["equity"])
                peak = max(peak, equity)
                drawdown = peak - equity
                writer.writerow(
                    {
                        "time": point["time"],
                        "balance": f"{float(point['balance']):.6f}",
                        "equity": f"{equity:.6f}",
                        "drawdown": f"{drawdown:.6f}",
                        "drawdown_percent": f"{(drawdown / peak * 100.0) if peak else 0.0:.4f}",
                        "open_positions": point.get("open_positions", 0),
                    }
                )
            handle.flush()
            os.fsync(handle.fileno())
    except BaseException:
        try:
            target.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    return target
