"""Shared test fixtures. Values here are test inputs, not approved defaults."""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime

from xauusd_bot.confluence import build_candidates
from xauusd_bot.config import (
    AccountSettings,
    BacktestSettings,
    CostSettings,
    DataSettings,
    ExecutionSettings,
    OrderSettings,
    Settings,
    StrategySettings,
    validate_settings,
)
from xauusd_bot.eligibility import EligibilityEngine, Evaluation
from xauusd_bot.levels import Level, LevelSet
from xauusd_bot.market_data import BidAskCandle, Candle, Timeframe

INSTRUMENT = "XAUUSD"

MONTHLY_PRICES = [100.0, 110.0, 120.0, 130.0, 140.0, 150.0, 160.0, 170.0, 180.0]
# One Weekly line 2 pips from Monthly L0; every other Weekly line is >= 10 pips away.
NEAR_WEEKLY_PRICES = [100.2, 111.0, 121.0, 131.0, 141.0, 151.0, 161.0, 171.0, 181.0]
# No Weekly line within any Monthly tolerance.
FAR_WEEKLY_PRICES = [250.0, 260.0, 270.0, 280.0, 290.0, 300.0, 310.0, 320.0, 330.0]

# Market reference used by the strategy-level tests.
MARKET = 105.0


def candle(
    open_time: datetime,
    open_: float,
    high: float,
    low: float,
    close: float,
    volume: float = 0.0,
) -> Candle:
    return Candle(open_time, open_, high, low, close, volume)


def daily(year: int, month: int, day: int, o: float, h: float, l: float, c: float) -> Candle:
    return candle(datetime(year, month, day), o, h, l, c)


def period_open(timeframe: Timeframe, period: str) -> datetime:
    if timeframe is Timeframe.MONTHLY:
        year, month = (int(part) for part in period.split("-"))
        return datetime(year, month, 1)
    year, week = period.split("-W")
    return datetime.fromisocalendar(int(year), int(week), 1)


def price_levels(
    prices: list[float],
    timeframe: Timeframe = Timeframe.MONTHLY,
    period: str = "2025-01",
) -> LevelSet:
    if len(prices) != 9:
        raise AssertionError("level sets must contain exactly nine prices")
    open_time = period_open(timeframe, period)
    base = candle(open_time, prices[0], max(prices), min(prices), prices[-1])
    levels = tuple(
        Level(INSTRUMENT, timeframe, period, index, price)
        for index, price in enumerate(prices)
    )
    return LevelSet(INSTRUMENT, timeframe, base, levels)


def standard_monthly(period: str = "2025-01") -> LevelSet:
    return price_levels(MONTHLY_PRICES, Timeframe.MONTHLY, period)


def near_weekly(period: str = "2025-W04") -> LevelSet:
    return price_levels(NEAR_WEEKLY_PRICES, Timeframe.WEEKLY, period)


def far_weekly(period: str = "2025-W04") -> LevelSet:
    return price_levels(FAR_WEEKLY_PRICES, Timeframe.WEEKLY, period)


def make_settings(
    *,
    strategy: dict[str, object] | None = None,
    orders: dict[str, object] | None = None,
    account: dict[str, object] | None = None,
    costs: dict[str, object] | None = None,
    execution: dict[str, object] | None = None,
    backtest: dict[str, object] | None = None,
) -> Settings:
    """Fully resolved settings for exercising the pipeline in tests."""
    strategy_settings = replace(
        StrategySettings(
            confluence_tolerance_pips=5.0,
            confluence_entry_reference="midpoint",
            line_credit_ownership="monthly",
            order_sides=("BUY",),
            refresh_position_policy="close_all",
        ),
        **(strategy or {}),
    )
    settings = Settings(
        instrument=INSTRUMENT,
        data=DataSettings(legacy_period_aggregation_enabled=True),
        account=replace(AccountSettings(), **(account or {})),
        orders=replace(OrderSettings(), **(orders or {})),
        strategy=strategy_settings,
        execution=replace(ExecutionSettings(), **(execution or {})),
        costs=replace(CostSettings(), **(costs or {})),
        backtest=replace(BacktestSettings(), **(backtest or {})),
        project_root=".",
    )
    return validate_settings(settings)


def evaluate_candidates(
    settings: Settings,
    monthly: LevelSet | None = None,
    weekly: LevelSet | None = None,
    used: tuple[str, ...] = (),
    market_price: float | None = None,
) -> tuple[object, tuple[Evaluation, ...]]:
    monthly = monthly or standard_monthly()
    weekly = weekly or near_weekly()
    result = build_candidates(
        monthly, weekly, settings.strategy.confluence_tolerance_pips
    )
    engine = EligibilityEngine(
        settings.strategy.confluence_entry_reference,
        settings.strategy.line_credit_ownership,
    )
    return result, engine.evaluate(result.candidates, used, market_price)


def backtest_candles(exit_mode: str = "tp", open_price: float = MARKET) -> list[Candle]:
    """April 2025 setup; April closes on May 1, the first cycle bar.

    April monthly range: 100..180. Week 2025-W17 range: 131..148 (no line is
    within 1 pip of a Monthly line).

    With the default market price (105) the nearest eligible line below the
    market is Monthly L0 (100), so a single BUY limit at 100.50 is planned.
    The 2025-05-01 bar fills it intrabar without reaching either bracket, and
    the 2025-05-02 bar resolves the bracket.
    """
    bars = [
        daily(2025, 4, 1, 150, 160, 140, 155),
        daily(2025, 4, 2, 155, 180, 150, 170),
        daily(2025, 4, 3, 170, 170, 100, 110),
        daily(2025, 4, 4, 110, 160, 140, 150),
        daily(2025, 4, 7, 150, 158, 140, 150),
        daily(2025, 4, 8, 150, 155, 145, 150),
        daily(2025, 4, 14, 150, 158, 140, 150),
        daily(2025, 4, 15, 150, 155, 145, 150),
        daily(2025, 4, 21, 140, 148, 140, 145),
        daily(2025, 4, 22, 145, 147, 131, 135),
        daily(2025, 4, 23, 135, 145, 135, 140),
        daily(2025, 4, 24, 140, 146, 138, 142),
        daily(2025, 4, 25, 142, 145, 140, 143),
        daily(2025, 4, 28, 143, 146, 132, 140),
        daily(2025, 4, 29, 140, 145, 133, 138),
        daily(2025, 4, 30, 138, 144, 134, 140),
        # First bar of the new cycle: the 100.50 BUY limit fills, neither
        # bracket is reached (high 106 < 106.50, low 99 > 94.50).
        daily(2025, 5, 1, open_price, 106, 99, 100),
    ]
    if exit_mode == "tp":
        bars.append(daily(2025, 5, 2, 100, 117, 105.1, 116))
    elif exit_mode == "sl":
        bars.append(daily(2025, 5, 2, 100, 103, 94, 95))
    elif exit_mode == "none":
        pass
    else:
        raise AssertionError(f"unknown exit mode: {exit_mode}")
    return bars


def daily_bid_ask(
    year: int, month: int, day: int, o: float, h: float, l: float, c: float
) -> BidAskCandle:
    """A daily BidAskCandle whose ask is the bid plus a tiny default spread.

    This keeps the fixture numbers identical to backtest_candles while still
    exercising the BidAsk path through PaperBroker._quotes.
    """
    spread = 0.30
    ask = o + spread
    return BidAskCandle(
        open_time=datetime(year, month, day),
        bid_open=o,
        bid_high=h,
        bid_low=l,
        bid_close=c,
        ask_open=ask,
        ask_high=h + spread,
        ask_low=l + spread,
        ask_close=c + spread,
        spread_close=spread,
    )


def _bid_ask_open_price(
    year: int, month: int, day: int, o: float, h: float, l: float, c: float
) -> BidAskCandle:
    return daily_bid_ask(year, month, day, o, h, l, c)


def backtest_bid_ask_candles(exit_mode: str = "tp", open_price: float = MARKET) -> list[BidAskCandle]:
    """BidAsk analogue of backtest_candles that returns BidAskCandle objects.

    These are used by the BidAsk-specific spread-warning tests. The price
    numbers are intentionally identical to backtest_candles so that the same
    test assertions continue to hold; only the quote type changes.
    """
    bars = [
        daily_bid_ask(2025, 4, 1, 150, 160, 140, 155),
        daily_bid_ask(2025, 4, 2, 155, 180, 150, 170),
        daily_bid_ask(2025, 4, 3, 170, 170, 100, 110),
        daily_bid_ask(2025, 4, 4, 110, 160, 140, 150),
        daily_bid_ask(2025, 4, 7, 150, 158, 140, 150),
        daily_bid_ask(2025, 4, 8, 150, 155, 145, 150),
        daily_bid_ask(2025, 4, 14, 150, 158, 140, 150),
        daily_bid_ask(2025, 4, 15, 150, 155, 145, 150),
        daily_bid_ask(2025, 4, 21, 140, 148, 140, 145),
        daily_bid_ask(2025, 4, 22, 145, 147, 131, 135),
        daily_bid_ask(2025, 4, 23, 135, 145, 135, 140),
        daily_bid_ask(2025, 4, 24, 140, 146, 138, 142),
        daily_bid_ask(2025, 4, 25, 142, 145, 140, 143),
        daily_bid_ask(2025, 4, 28, 143, 146, 132, 140),
        daily_bid_ask(2025, 4, 29, 140, 145, 133, 138),
        daily_bid_ask(2025, 4, 30, 138, 144, 134, 140),
        # First bar of the new cycle: the 100.50 BUY limit fills, neither
        # bracket is reached (bid high 106 < 106.50, bid low 99 > 94.50).
        daily_bid_ask(2025, 5, 1, open_price, 106, 99, 100),
    ]
    if exit_mode == "tp":
        bars.append(daily_bid_ask(2025, 5, 2, 100, 117, 105.1, 116))
    elif exit_mode == "sl":
        bars.append(daily_bid_ask(2025, 5, 2, 100, 103, 94, 95))
    elif exit_mode == "none":
        pass
    else:
        raise AssertionError(f"unknown exit mode: {exit_mode}")
    return bars
    """BidAsk analogue of backtest_candles that returns BidAskCandle objects.

    These are used by the BidAsk-specific spread-warning tests. The price
    numbers are intentionally identical to backtest_candles so that the same
    test assertions continue to hold; only the quote type changes.
    """
    bars = [
        daily_bid_ask(2025, 4, 1, 150, 160, 140, 155),
        daily_bid_ask(2025, 4, 2, 155, 180, 150, 170),
        daily_bid_ask(2025, 4, 3, 170, 170, 100, 110),
        daily_bid_ask(2025, 4, 4, 110, 160, 140, 150),
        daily_bid_ask(2025, 4, 7, 150, 158, 140, 150),
        daily_bid_ask(2025, 4, 8, 150, 155, 145, 150),
        daily_bid_ask(2025, 4, 14, 150, 158, 140, 150),
        daily_bid_ask(2025, 4, 15, 150, 155, 145, 150),
        daily_bid_ask(2025, 4, 21, 140, 148, 140, 145),
        daily_bid_ask(2025, 4, 22, 145, 147, 131, 135),
        daily_bid_ask(2025, 4, 23, 135, 145, 135, 140),
        daily_bid_ask(2025, 4, 24, 140, 146, 138, 142),
        daily_bid_ask(2025, 4, 25, 142, 145, 140, 143),
        daily_bid_ask(2025, 4, 28, 143, 146, 132, 140),
        daily_bid_ask(2025, 4, 29, 140, 145, 133, 138),
        daily_bid_ask(2025, 4, 30, 138, 144, 134, 140),
        # First bar of the new cycle: the 100.50 BUY limit fills, neither
        # bracket is reached (bid high 106 < 106.50, bid low 99 > 94.50).
        daily_bid_ask(2025, 5, 1, open_price, 106, 99, 100),
    ]
    if exit_mode == "tp":
        bars.append(daily_bid_ask(2025, 5, 2, 100, 117, 105.1, 116))
    elif exit_mode == "sl":
        bars.append(daily_bid_ask(2025, 5, 2, 100, 103, 94, 95))
    elif exit_mode == "none":
        pass
    else:
        raise AssertionError(f"unknown exit mode: {exit_mode}")
    return bars
