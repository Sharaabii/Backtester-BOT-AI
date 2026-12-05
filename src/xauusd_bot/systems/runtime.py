"""Composition root for the V1.5 systems running as one modular monolith."""

from __future__ import annotations

from dataclasses import dataclass

from ..config import Settings
from ..period_sources import NativePeriodCandleFeed, PeriodSourceError
from ..session_calendar import SessionCalendar
from ..streaming import IncrementalPeriodAggregator, ReplayFeed
from .analysis import TradeAnalysisSystem
from .data import CandleDataSystem
from .execution import ExecutionSystem
from .levels import LegacyAggregationLevelSystem, NumericLineGenerationSystem
from .trading import TradingSystem


@dataclass(frozen=True)
class TradingRuntime:
    """Five independent systems composed for one replay execution."""

    data: CandleDataSystem
    levels: NumericLineGenerationSystem | LegacyAggregationLevelSystem
    trading: TradingSystem
    execution: ExecutionSystem
    analysis: TradeAnalysisSystem

    @classmethod
    def for_replay(
        cls,
        feed: ReplayFeed,
        settings: Settings,
        *,
        calendar: SessionCalendar | None = None,
        strategy_factory=None,
        broker_factory=None,
    ) -> "TradingRuntime":
        monthly_path = settings.monthly_levels_path()
        weekly_path = settings.weekly_levels_path()
        if (monthly_path is None) != (weekly_path is None):
            raise ValueError("both native Monthly and Weekly level sources must be configured")

        native_source = None
        if monthly_path is not None and weekly_path is not None:
            # File access, structural validation, hashing and chronological
            # publication belong to the Data System, not to the Line System.
            native_source = NativePeriodCandleFeed(
                monthly_path, weekly_path, settings.instrument
            )
        data_system = CandleDataSystem(feed, native_period_source=native_source)

        if native_source is not None:
            level_system = NumericLineGenerationSystem(
                settings.instrument,
                source_metadata=native_source.metadata,
            )
        elif settings.data.legacy_period_aggregation_enabled:
            level_system = LegacyAggregationLevelSystem(
                IncrementalPeriodAggregator(settings.instrument, calendar=calendar)
            )
        else:
            raise ValueError(
                "native Monthly and Weekly level sources are required; "
                "M15 aggregation is disabled by data.legacy_period_aggregation_enabled=false"
            )

        from ..broker import PaperBroker
        from ..strategy import Strategy

        selected_strategy_factory = strategy_factory or Strategy
        selected_broker_factory = broker_factory or PaperBroker
        return cls(
            data=data_system,
            levels=level_system,
            trading=TradingSystem(settings, selected_strategy_factory(settings)),
            execution=ExecutionSystem(selected_broker_factory(settings)),
            analysis=TradeAnalysisSystem(settings.data.display_timezone),
        )
