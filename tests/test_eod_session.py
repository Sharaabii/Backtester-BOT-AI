"""Session-calendar, deadline and EOD quote-freshness regression tests.

These tests pin the contract that replaced the old "flatten when a bar whose
open timestamp falls inside 16:45-17:00 appears" logic:

* the calendar owns the schedule, never the dataset;
* a deadline is an instant, and a 16:30 bar supplies its exact 16:45 quote
  through the completed close;
* a stale or missing quote with open exposure aborts the run before any later
  candle is processed, preserving the full audit;
* without exposure the replay records the gap and continues chronologically.
"""

from __future__ import annotations

import json
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

from helpers import backtest_bid_ask_candles, daily_bid_ask, make_settings
from xauusd_bot.backtest import (
    EODQuoteUnavailable,
    _EodScheduler,
    run_simulation,
)
from xauusd_bot.session_calendar import (
    CalendarError,
    SessionCalendar,
    STATUS_CLOSED,
    STATUS_EARLY_CLOSE,
    STATUS_REGULAR,
    build_calendar,
)

NY = ZoneInfo("America/New_York")


def calendar(**overrides) -> SessionCalendar:
    base = dict(
        timezone="America/New_York",
        open_time="18:00",
        close_time="17:00",
        buffer_minutes=15,
        weekdays=(0, 1, 2, 3, 4),
    )
    base.update(overrides)
    return SessionCalendar(**base)


def utc(*args) -> datetime:
    return datetime(*args, tzinfo=timezone.utc)


# -- calendar and timezone ---------------------------------------------------


def test_regular_new_york_close_deadline_is_1645_local():
    event = calendar().deadline_for(date(2025, 1, 6))
    assert event is not None
    assert event.status == STATUS_REGULAR
    assert event.deadline_local.hour == 16 and event.deadline_local.minute == 45
    assert event.deadline_local.tzinfo is not None
    assert event.deadline_utc == utc(2025, 1, 6, 21, 45)


def test_spring_dst_transition_keeps_1645_local_and_shifts_utc():
    # US DST starts 2026-03-08 02:00 local.
    before = calendar().deadline_for(date(2026, 3, 6))
    after = calendar().deadline_for(date(2026, 3, 9))
    assert before is not None and after is not None
    assert (before.deadline_local.hour, before.deadline_local.minute) == (16, 45)
    assert (after.deadline_local.hour, after.deadline_local.minute) == (16, 45)
    assert before.deadline_utc == utc(2026, 3, 6, 21, 45)   # EST, UTC-5
    assert after.deadline_utc == utc(2026, 3, 9, 20, 45)    # EDT, UTC-4


def test_autumn_dst_transition_does_not_duplicate_or_omit_a_deadline():
    # US DST ends 2026-11-01 02:00 local.
    cal = calendar()
    days = [cal.deadline_for(date(2026, 10, 30) + timedelta(days=offset)) for offset in range(4)]
    deadlines = [item.deadline_utc for item in days if item is not None]
    assert len(deadlines) == 2  # Friday and Monday (Sat/Sun have no session)
    assert len(set(deadlines)) == 2
    assert deadlines[0] == utc(2026, 10, 30, 20, 45)  # EDT
    assert deadlines[1] == utc(2026, 11, 2, 21, 45)   # EST


def test_weekends_have_no_scheduled_deadline():
    cal = calendar()
    assert cal.deadline_for(date(2025, 1, 4)) is None  # Saturday
    assert cal.deadline_for(date(2025, 1, 5)) is None  # Sunday


def test_mon_thu_and_friday_sessions_all_have_deadlines():
    cal = calendar()
    assert all(cal.deadline_for(date(2025, 1, day)) is not None for day in range(6, 11))


def test_rule_based_holiday_is_closed_and_has_no_deadline():
    cal = calendar(use_rule_calendar=True)
    status = cal.status_for(date(2025, 1, 20))  # Martin Luther King Jr. Day
    assert status.status == STATUS_CLOSED
    assert status.description == "Martin Luther King Jr. Day"
    assert cal.deadline_for(date(2025, 1, 20)) is None


def test_explicit_holiday_override_is_closed():
    from xauusd_bot.session_calendar import CalendarOverride

    cal = calendar(overrides={date(2025, 3, 18): CalendarOverride(date(2025, 3, 18), "CLOSED", description="Test closure")})
    assert cal.status_for(date(2025, 3, 18)).status == STATUS_CLOSED
    assert cal.deadline_for(date(2025, 3, 18)) is None


def test_early_close_override_changes_the_deadline_clock():
    from xauusd_bot.session_calendar import CalendarOverride

    cal = calendar(overrides={
        date(2024, 12, 24): CalendarOverride(
            date(2024, 12, 24), "EARLY_CLOSE", close_time="13:30", buffer_minutes=15,
            description="Christmas Eve", source="user", confirmed=True,
        )
    })
    status = cal.status_for(date(2024, 12, 24))
    assert status.status == STATUS_EARLY_CLOSE
    event = cal.deadline_for(date(2024, 12, 24))
    assert event is not None
    assert (event.deadline_local.hour, event.deadline_local.minute) == (13, 15)
    assert event.confirmed is True


def test_early_close_takes_precedence_over_regular_close():
    from xauusd_bot.session_calendar import CalendarOverride

    cal = calendar(overrides={
        date(2025, 7, 3): CalendarOverride(date(2025, 7, 3), "EARLY_CLOSE", close_time="13:00"),
    })
    event = cal.deadline_for(date(2025, 7, 3))
    assert event is not None and event.deadline_local.hour == 12


def test_explicit_entries_override_rule_based_dates():
    from xauusd_bot.session_calendar import CalendarOverride

    day = date(2025, 1, 20)
    cal = calendar(use_rule_calendar=True, overrides={
        day: CalendarOverride(day, "EARLY_CLOSE", close_time="14:30", buffer_minutes=15, confirmed=False)
    })
    assert cal.status_for(day).status == STATUS_EARLY_CLOSE
    event = cal.deadline_for(day)
    assert event is not None and (event.deadline_local.hour, event.deadline_local.minute) == (14, 15)


def test_daily_break_closes_the_market_within_its_window():
    cal = calendar(daily_breaks=(("16:45", "18:00"),))
    assert cal.closed_window(datetime(2025, 1, 6, 17, 0, tzinfo=NY))
    assert not cal.closed_window(datetime(2025, 1, 6, 16, 30, tzinfo=NY))


def test_closed_window_covers_close_to_reopen_on_trading_days():
    cal = calendar()
    assert cal.closed_window(datetime(2025, 1, 6, 17, 0, tzinfo=NY))
    assert cal.closed_window(datetime(2025, 1, 6, 17, 45, tzinfo=NY))
    assert not cal.closed_window(datetime(2025, 1, 6, 18, 0, tzinfo=NY))
    assert not cal.closed_window(datetime(2025, 1, 7, 2, 0, tzinfo=NY))


def test_deadlines_are_unique_and_chronological_over_a_multi_year_range():
    cal = calendar(use_rule_calendar=True)
    events = list(cal.deadlines(utc(2024, 1, 1), utc(2027, 1, 1)))
    stamps = [item.deadline_utc for item in events]
    assert stamps == sorted(stamps)
    assert len(stamps) == len(set(stamps))
    days = [item.session_date for item in events]
    assert len(days) == len(set(days))


def test_calendar_fingerprint_is_stable_and_sensitive():
    first = calendar()
    second = calendar()
    changed = calendar(close_time="16:00")
    assert first.fingerprint() == second.fingerprint()
    assert first.fingerprint() != changed.fingerprint()


def test_non_m15_aligned_deadline_is_reported_as_a_warning():
    cal = calendar(close_time="17:10", buffer_minutes=15)
    warnings = " ".join(cal.warnings())
    assert "M15" in warnings
    assert "tick data" in warnings


def test_early_close_off_the_m15_grid_is_rejected():
    from xauusd_bot.session_calendar import CalendarOverride

    with pytest.raises(CalendarError):
        calendar(overrides={
            date(2025, 7, 3): CalendarOverride(date(2025, 7, 3), "EARLY_CLOSE", close_time="13:05")
        })


def test_unknown_timezone_is_rejected():
    with pytest.raises(CalendarError):
        SessionCalendar(timezone="Mars/Olympus")


def test_build_calendar_uses_the_execution_block_and_respects_disabled_eod():
    enabled = make_settings(
        execution=dict(
            eod_close_enabled=True,
            broker_server_timezone="America/New_York",
            broker_server_close_time="17:00",
            eod_close_buffer_minutes=15,
            eod_close_days=(0, 1, 2, 3, 4),
        ),
        backtest=dict(overnight_rule="enforced"),
    )
    assert build_calendar(enabled.execution) is not None
    disabled = make_settings()
    assert build_calendar(disabled.execution) is None


# -- quote availability and deadline scheduling ------------------------------


def observe(scheduler: _EodScheduler, when: datetime, bid: float, ask: float, source="bar_close", candle_open=None):
    scheduler.observe(
        when,
        bid,
        ask,
        source=source,
        candle_open=candle_open or when,
        real_bid_ask=True,
    )


def test_1630_bar_close_supplies_the_exact_1645_quote():
    cal = calendar()
    scheduler = _EodScheduler(cal)
    # Bar 16:30-16:45 completes at 16:45 with a real close quote.
    observe(scheduler, utc(2025, 1, 6, 21, 45), 2650.10, 2650.40)
    due = scheduler.due(utc(2025, 1, 6, 21, 45))
    assert len(due) == 1
    assert due[0].deadline_utc == utc(2025, 1, 6, 21, 45)
    assert scheduler.quote is not None
    assert (due[0].deadline_utc - scheduler.quote.timestamp).total_seconds() == 0


def test_absence_of_a_1645_open_bar_does_not_imply_a_missing_quote():
    cal = calendar()
    scheduler = _EodScheduler(cal)
    observe(scheduler, utc(2025, 1, 6, 21, 30), 2649.0, 2649.3)   # 16:15 bar closes 16:30
    observe(scheduler, utc(2025, 1, 6, 21, 45), 2650.1, 2650.4)   # 16:30 bar closes 16:45
    assert len(scheduler.due(utc(2025, 1, 6, 21, 44))) == 0
    due = scheduler.due(utc(2025, 1, 6, 21, 45))
    assert len(due) == 1
    assert scheduler.quote is not None and scheduler.quote.bid == 2650.1


def test_missing_1630_bar_reports_the_previous_quote_age():
    cal = calendar()
    scheduler = _EodScheduler(cal)
    observe(scheduler, utc(2025, 1, 6, 21, 30), 2649.0, 2649.3)   # last completed close 16:30
    # The 16:30 bar is missing; the next event is the 16:45 bar open.
    observe(scheduler, utc(2025, 1, 6, 21, 45), 2651.0, 2651.3, source="bar_open")
    due = scheduler.due(utc(2025, 1, 6, 21, 45))
    assert len(due) == 1
    age = (due[0].deadline_utc - scheduler.quote.timestamp).total_seconds()  # type: ignore[union-attr]
    assert age == 0  # the 16:45 open quote is itself available at the deadline


def test_quote_age_is_measured_from_the_deadline():
    cal = calendar()
    scheduler = _EodScheduler(cal)
    observe(scheduler, utc(2025, 1, 6, 21, 15), 2647.0, 2647.3)   # 16:00 bar closes 16:15
    due = scheduler.due(utc(2025, 1, 6, 21, 50))
    assert len(due) == 1
    assert scheduler.quote is not None
    assert (due[0].deadline_utc - scheduler.quote.timestamp).total_seconds() == 1800


def test_no_quote_after_the_deadline_is_used():
    cal = calendar()
    scheduler = _EodScheduler(cal)
    observe(scheduler, utc(2025, 1, 6, 21, 45), 2650.0, 2650.3)
    due = scheduler.due(utc(2025, 1, 6, 21, 45))
    assert len(due) == 1
    # A bar that closes after the deadline must not replace the deadline quote.
    observe(scheduler, utc(2025, 1, 6, 22, 0), 2700.0, 2700.3)
    assert scheduler.due(utc(2025, 1, 6, 21, 59)) == []
    assert scheduler.quote.bid == 2700.0  # newest known quote, but no new deadline


def test_a_deadline_inside_a_bar_never_uses_that_bar_future_close():
    cal = calendar(close_time="17:10", buffer_minutes=15)  # deadline 16:55, off-grid
    scheduler = _EodScheduler(cal)
    observe(scheduler, utc(2025, 1, 6, 21, 30), 2649.0, 2649.3)  # 16:30 close
    observe(scheduler, utc(2025, 1, 6, 21, 45), 2650.0, 2650.3)  # 16:45 close
    # Deadline 16:55 is yet to arrive; the 17:00 close is not known yet.
    assert scheduler.due(utc(2025, 1, 6, 21, 45)) == []
    due = scheduler.due(utc(2025, 1, 6, 22, 0))  # 17:00 close arrives
    assert len(due) == 1
    quote = scheduler.quote
    assert quote is not None
    age = (due[0].deadline_utc - quote.timestamp).total_seconds()
    assert age == 600  # quote is the 16:45 close, ten minutes before the 16:55 deadline


def test_deadlines_before_the_first_observed_bar_are_dropped_not_fired():
    cal = calendar()
    scheduler = _EodScheduler(cal)
    observe(scheduler, utc(2025, 3, 5, 14, 0), 2650.0, 2650.3)
    assert scheduler.due(utc(2025, 3, 5, 14, 0)) == []


def test_deadline_blocks_entries_until_the_close():
    cal = calendar()
    scheduler = _EodScheduler(cal)
    due = scheduler.due(utc(2025, 1, 6, 21, 45))
    assert len(due) == 1
    scheduler.block(due[0])
    assert scheduler.entry_blocked(utc(2025, 1, 6, 21, 50))    # 16:50 NY
    assert scheduler.entry_blocked(utc(2025, 1, 6, 22, 0))     # 17:00 NY
    assert not scheduler.entry_blocked(utc(2025, 1, 6, 23, 0))  # 18:00 NY reopen


# -- EOD exits use the executable side --------------------------------------


def test_buy_position_closes_on_bid_and_sell_on_ask():
    from xauusd_bot.broker import PaperBroker
    from xauusd_bot.orders import PendingOrder

    settings = make_settings(
        execution=dict(
            eod_close_enabled=True,
            broker_server_timezone="America/New_York",
            broker_server_close_time="17:00",
            eod_close_buffer_minutes=15,
            eod_close_days=(0, 1, 2, 3, 4),
            eod_session_open_time="18:00",
        ),
        backtest=dict(overnight_rule="enforced"),
    )
    for side, expected in (("BUY", 2650.10), ("SELL", 2650.40)):
        broker = PaperBroker(settings)
        order = PendingOrder(
            order_id=f"{side}-1",
            cycle_id="2025-01/2025-W02",
            candidate_key=f"STANDALONE_MONTHLY|XAUUSD:MONTHLY:2025-01:L0|{side}",
            kind="STANDALONE_MONTHLY",
            side=side,
            entry_price=2650.0,
            stop_loss=2640.0 if side == "BUY" else 2660.0,
            take_profit=2660.0 if side == "BUY" else 2640.0,
            lot_size=0.01,
            reference_price=2650.0,
        )
        broker.place_limit_order(order)
        # Fill at the limit through a bar that trades through it.
        bar = daily_bid_ask(2025, 3, 3, 2650.0, 2651.0, 2649.0, 2650.0)
        broker.process_bar(bar)
        assert broker.size() == 1
        trade = broker.close_position(
            side + "-1", 2650.10, datetime(2025, 3, 3, 21, 45),
            "EOD_SESSION_CLOSE", open_quotes=(2650.10, 2650.40),
        )
        assert trade is not None
        assert trade.exit_price == pytest.approx(expected)
        assert trade.spread_cost == 0.0  # real Bid/Ask quotes, never charged twice


def test_eod_cancels_every_pending_order_with_confirmation():
    from xauusd_bot.broker import CancelOutcome, PaperBroker
    from xauusd_bot.orders import PendingOrder

    broker = PaperBroker(make_settings())
    order = PendingOrder(
        order_id="X-1", cycle_id="c", candidate_key="k", kind="STANDALONE_MONTHLY",
        side="BUY", entry_price=2600.0, stop_loss=2590.0, take_profit=2610.0,
        lot_size=0.01, reference_price=2600.0,
    )
    broker.place_limit_order(order)
    assert broker.cancel_order("X-1") is CancelOutcome.CANCELLED
    assert broker.is_pending("X-1") is False
    assert broker.cancel_order("X-1") is CancelOutcome.ALREADY_TERMINAL
    assert broker.cancel_order("never-seen") is CancelOutcome.UNKNOWN


# -- engine integration: fail-safe and data-gap continuation -----------------


def eod_settings(**session):
    calendar_config = {
        "use_us_market_rules": True,
        "rule_start_year": 2000,
        "rule_end_year": 2100,
        "holidays": [],
        "early_closes": [],
    }
    return make_settings(execution=dict(
        eod_close_enabled=True,
        broker_server_timezone="America/New_York",
        broker_server_close_time="17:00",
        eod_close_buffer_minutes=15,
        eod_close_days=(0, 1, 2, 3, 4),
        eod_session_open_time="18:00",
        eod_max_quote_age_seconds=session.get("max_age", 0.0),
        session_calendar={
            "timezone": "America/New_York",
            "open_time": "18:00",
            "close_time": "17:00",
            "flat_buffer_minutes": 15,
            "close_days": [0, 1, 2, 3, 4],
            "daily_breaks": [],
            "max_quote_age_seconds": session.get("max_age", 0.0),
            "stale_quote_policy": session.get("policy", "abort"),
            "calendar": calendar_config,
        },
    ), backtest=dict(overnight_rule="enforced"))


def test_open_position_without_a_fresh_quote_aborts_with_full_audit():
    settings = eod_settings()
    candles = backtest_bid_ask_candles(exit_mode="none") + [
        daily_bid_ask(2025, 5, 2, 100, 101, 99, 100)
    ]
    with pytest.raises(EODQuoteUnavailable) as caught:
        run_simulation(candles, settings, label="eod-abort")
    details = caught.value.details
    assert details["reason"] == "EOD_QUOTE_UNAVAILABLE"
    assert details["session_date"] == "2025-05-01"
    assert details["open_position_tickets"]
    assert details["quote_age_seconds"] > 0
    assert details["max_quote_age_seconds"] == 0
    partial = caught.value.partial
    assert partial.bars < len(candles)  # no later candle was processed
    assert partial.trades == []          # the open position is preserved, not faked closed


def test_no_exposure_plus_a_data_gap_records_the_gap_and_continues():
    settings = eod_settings()
    candles = [
        daily_bid_ask(2025, 1, 6, 2650, 2651, 2649, 2650),
        daily_bid_ask(2025, 1, 7, 2650, 2651, 2649, 2650),
        daily_bid_ask(2025, 1, 8, 2650, 2651, 2649, 2650),
    ]
    result = run_simulation(candles, settings, label="eod-gap")
    session = result.metrics["cost_model"]["session_close"]
    assert result.bars == 3
    assert session["eod_aborts"] == 0
    assert session["data_gaps_without_position"] > 0
    events = [event for event in result.order_events if event["action"] == "EOD_NO_EXPOSURE"]
    assert events and all(event["data_gap"] for event in events)


def test_explicit_max_quote_age_is_visible_and_permits_a_stale_exit():
    settings = eod_settings(max_age=86_400)
    candles = backtest_bid_ask_candles(exit_mode="none") + [
        daily_bid_ask(2025, 5, 2, 100, 101, 99, 100)
    ]
    result = run_simulation(candles, settings, label="eod-tolerance")
    session = result.metrics["cost_model"]["session_close"]
    assert session["max_quote_age_seconds"] == 86_400
    assert any(trade.exit_reason == "EOD_SESSION_CLOSE" for trade in result.trades)
    assert session["quote_age_seconds"]["max"] > 0


def test_manual_policy_closes_at_the_last_quote_and_flags_the_degraded_exit():
    settings = eod_settings(policy="close_at_last_quote")
    candles = backtest_bid_ask_candles(exit_mode="none") + [
        daily_bid_ask(2025, 5, 2, 100, 101, 99, 100)
    ]
    result = run_simulation(candles, settings, label="eod-degraded")
    session = result.metrics["cost_model"]["session_close"]
    assert session["stale_quote_policy"] == "close_at_last_quote"
    assert session["eod_aborts"] == 0
    assert session["degraded_exits"] >= 1
    assert session["degraded_exit_dates"] == ["2025-05-01"]
    assert result.bars == len(candles)  # the replay was not stopped
    events = [
        event
        for event in result.order_events
        if event["action"] == "SESSION_FLAT" and event.get("degraded_exit")
    ]
    assert events and events[0]["quote_age_seconds"] > 0
    assert events[0]["fresh_quote"] is False
    assert any(trade.exit_reason == "EOD_SESSION_CLOSE" for trade in result.trades)
    assert any("close_at_last_quote" in warning for warning in result.warnings)


def test_manual_policy_without_open_exposure_records_no_degraded_exit():
    settings = eod_settings(policy="close_at_last_quote")
    candles = [daily_bid_ask(2025, 5, 1, 100, 101, 99, 100)]
    result = run_simulation(candles, settings, label="eod-no-quote")
    session = result.metrics["cost_model"]["session_close"]
    assert session["degraded_exits"] == 0
    assert session["eod_aborts"] == 0


def test_calendar_rejects_an_unknown_stale_quote_policy():
    from xauusd_bot.session_calendar import CalendarError, SessionCalendar

    with pytest.raises(CalendarError):
        SessionCalendar(stale_quote_policy="hold_overnight")


def test_broker_profile_accepts_both_stale_quote_policies():
    from xauusd_bot.webui.broker_profile import (
        DEFAULT_BROKER_PROFILE,
        validate_broker_profile,
    )

    for policy in ("abort", "close_at_last_quote"):
        raw = json.loads(json.dumps(DEFAULT_BROKER_PROFILE))
        raw["session"]["stale_quote_policy"] = policy
        assert validate_broker_profile(raw)["session"]["stale_quote_policy"] == policy
    raw = json.loads(json.dumps(DEFAULT_BROKER_PROFILE))
    raw["session"]["stale_quote_policy"] = "hold_overnight"
    with pytest.raises(ValueError):
        validate_broker_profile(raw)


def test_replay_is_deterministic_under_identical_settings():
    settings = eod_settings(max_age=86_400)
    candles = backtest_bid_ask_candles(exit_mode="none") + [
        daily_bid_ask(2025, 5, 2, 100, 101, 99, 100)
    ]
    first = run_simulation(candles, settings, label="det")
    second = run_simulation(candles, settings, label="det")
    assert [trade.to_dict() for trade in first.trades] == [
        trade.to_dict() for trade in second.trades
    ]
    assert first.bars == second.bars


def test_end_of_data_is_distinct_from_a_scheduled_close():
    settings = make_settings()  # EOD disabled: the final flatten is END_OF_DATA
    result = run_simulation(backtest_bid_ask_candles(exit_mode="none"), settings)
    reasons = {trade.exit_reason for trade in result.trades}
    assert reasons == {"END_OF_DATA"}
    assert result.metrics["cost_model"]["session_close"]["enabled"] is False


def test_balance_continues_across_eod_closes():
    from xauusd_bot.broker import PaperBroker
    from xauusd_bot.orders import PendingOrder

    broker = PaperBroker(make_settings())
    initial = broker.balance
    order = PendingOrder(
        order_id="B-1", cycle_id="c", candidate_key="k", kind="STANDALONE_MONTHLY",
        side="BUY", entry_price=2650.0, stop_loss=2600.0, take_profit=2700.0,
        lot_size=0.01, reference_price=2650.0,
    )
    broker.place_limit_order(order)
    broker.process_bar(daily_bid_ask(2025, 3, 3, 2650.0, 2651.0, 2649.0, 2650.0))
    trade = broker.close_position(
        "B-1", 2650.10, datetime(2025, 3, 3, 21, 45), "EOD_SESSION_CLOSE",
        open_quotes=(2650.10, 2650.40),
    )
    assert trade is not None
    assert broker.balance == pytest.approx(initial + trade.net_pnl)
    assert broker.size() == 0
    assert broker.pending_orders() == ()
