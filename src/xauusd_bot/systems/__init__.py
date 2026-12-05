"""Composable application systems for the V1.5 modular trading pipeline.

The systems run in one Python process (modular monolith). They communicate
through immutable, numeric/data contracts rather than sharing UI or broker
internals. Importing this package has no runtime side effects.
"""

from .analysis import TradeAnalysisReport, TradeAnalysisSystem
from .advanced_analysis import AdvancedAnalysisError, AdvancedTradeAnalysisSystem, read_event_ledger
from .contracts import LineBook, NumericLine, NumericLineSnapshot
from .data import CandleDataSystem
from ..period_sources import CompletedPeriodCandle, NativePeriodCandleFeed
from .execution import ExecutionSystem
from .event_ledger import EventLedgerError, EventLedgerWriter
from .levels import NumericLineGenerationSystem
from .runtime import TradingRuntime
from .trading import StrategyDecision, TradingSystem

__all__ = [
    "AdvancedAnalysisError",
    "AdvancedTradeAnalysisSystem",
    "CandleDataSystem",
    "CompletedPeriodCandle",
    "ExecutionSystem",
    "EventLedgerError",
    "EventLedgerWriter",
    "LineBook",
    "NumericLine",
    "NativePeriodCandleFeed",
    "NumericLineGenerationSystem",
    "NumericLineSnapshot",
    "StrategyDecision",
    "TradeAnalysisReport",
    "TradeAnalysisSystem",
    "read_event_ledger",
    "TradingRuntime",
    "TradingSystem",
]
