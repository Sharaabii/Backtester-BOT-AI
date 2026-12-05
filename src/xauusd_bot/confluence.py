"""Confluence detection: Monthly/Weeky line overlap with explicit ambiguity.

The tolerance is a maximum *line-to-line distance* in pips. The resulting zone
spans exactly that distance (zone width == line-to-line distance); a tolerance
is never doubled to describe a zone.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum

from .levels import Level, LevelSet
from .market_data import Timeframe
from .reasons import ReasonCode
from .risk import price_to_pips

EPSILON_PIPS = 1e-9


class CandidateKind(StrEnum):
    CONFLUENCE = "CONFLUENCE"
    STANDALONE_MONTHLY = "STANDALONE_MONTHLY"
    STANDALONE_WEEKLY = "STANDALONE_WEEKLY"


class ReferenceMode(StrEnum):
    MONTHLY = "monthly"
    WEEKLY = "weekly"
    MIDPOINT = "midpoint"


@dataclass(frozen=True)
class Candidate:
    key: str
    kind: CandidateKind
    monthly: Level | None
    weekly: Level | None
    distance_pips: float | None = None
    zone_low: float | None = None
    zone_high: float | None = None
    ambiguous_weekly: tuple[str, ...] = ()

    @property
    def ambiguous(self) -> bool:
        return bool(self.ambiguous_weekly)

    def to_dict(self) -> dict[str, object]:
        return {
            "key": self.key,
            "kind": self.kind.value,
            "monthly": self.monthly.level_id if self.monthly else None,
            "monthly_price": self.monthly.price if self.monthly else None,
            "weekly": self.weekly.level_id if self.weekly else None,
            "weekly_price": self.weekly.price if self.weekly else None,
            "distance_pips": _round(self.distance_pips),
            "zone_low": self.zone_low,
            "zone_high": self.zone_high,
            "zone_width_pips": _round(
                None
                if self.zone_low is None or self.zone_high is None
                else price_to_pips(self.zone_high - self.zone_low)
            ),
            "ambiguous_weekly": list(self.ambiguous_weekly),
        }


def _round(value: float | None, digits: int = 6) -> float | None:
    return None if value is None else round(value, digits)


@dataclass(frozen=True)
class ConfluenceResult:
    tolerance_pips: float | None
    candidates: tuple[Candidate, ...]
    monthly_without_weekly: tuple[Level, ...]
    weekly_without_monthly: tuple[Level, ...]
    blocked_reasons: tuple[ReasonCode, ...]

    def to_dict(self) -> dict[str, object]:
        return {
            "tolerance_pips": self.tolerance_pips,
            "blocked_reasons": [reason.value for reason in self.blocked_reasons],
            "candidates": [candidate.to_dict() for candidate in self.candidates],
            "monthly_without_weekly": [
                level.level_id for level in self.monthly_without_weekly
            ],
            "weekly_without_monthly": [
                level.level_id for level in self.weekly_without_monthly
            ],
        }


def confluence_candidate_key(monthly: Level, weekly: Level) -> str:
    return f"{CandidateKind.CONFLUENCE.value}|{monthly.level_id}|{weekly.level_id}"


def standalone_monthly_key(monthly: Level) -> str:
    return f"{CandidateKind.STANDALONE_MONTHLY.value}|{monthly.level_id}"


def standalone_weekly_key(weekly: Level) -> str:
    return f"{CandidateKind.STANDALONE_WEEKLY.value}|{weekly.level_id}"


def reference_price(
    candidate: Candidate,
    mode: ReferenceMode | str | None,
    market_price: float | None = None,
) -> float | None:
    """Entry reference for a candidate, or ``None`` when it cannot be derived.

    Standalone Monthly candidates always reference their Monthly line.

    A confluence now selects its entry reference automatically according to
    the first-touch rule (no manual mode is required):

    * BUY (zone below the market) -> highest-priced eligible line.
    * SELL (zone above the market) -> lowest-priced eligible line.

    When ``mode`` is one of the legacy approved modes (``monthly``,
    ``weekly``, ``midpoint``) that explicit reference is still returned for
    backward compatibility. ``mode`` may also be ``"buy"`` or ``"sell"`` to
    request the corresponding first-touch line directly. When ``mode`` is
    ``None`` and ``market_price`` is supplied, the first-touch line is chosen
    automatically from the zone's location relative to the market; without a
    market price no automatic reference can be derived.
    """
    if candidate.kind is CandidateKind.STANDALONE_MONTHLY:
        return candidate.monthly.price if candidate.monthly else None
    if candidate.kind is not CandidateKind.CONFLUENCE:
        return None
    if candidate.monthly is None or candidate.weekly is None:
        # Ambiguous or incomplete confluence: no deterministic reference.
        return None
    m = candidate.monthly.price
    w = candidate.weekly.price
    mode_text = None if mode is None else str(mode).strip().lower()
    if mode_text in ("buy", "buy_limit", "first_touch_buy"):
        return max(m, w)
    if mode_text in ("sell", "sell_limit", "first_touch_sell"):
        return min(m, w)
    if mode_text in ("monthly",):
        return m
    if mode_text in ("weekly",):
        return w
    if mode_text in ("midpoint",):
        return (m + w) / 2.0
    if mode is None or mode_text in (None, "", "auto", "first_touch", "first-touched"):
        if market_price is None:
            return None
        lo, hi = (m, w) if m <= w else (w, m)
        if hi < market_price:
            return hi  # zone below market -> BUY -> highest line
        if lo > market_price:
            return lo  # zone above market -> SELL -> lowest line
        # Zone straddles the market: fall back to midpoint side.
        mid = (m + w) / 2.0
        if mid < market_price:
            return hi
        if mid > market_price:
            return lo
        return mid
    # Legacy ReferenceMode enum values.
    try:
        resolved = ReferenceMode(mode_text)
    except ValueError:
        return None
    if resolved is ReferenceMode.MONTHLY:
        return m
    if resolved is ReferenceMode.WEEKLY:
        return w
    return (m + w) / 2.0


def build_candidates(
    monthly: LevelSet,
    weekly: LevelSet,
    tolerance_pips: float | None,
) -> ConfluenceResult:
    """Detect confluences and standalone lines under one tolerance."""
    if monthly.timeframe is not Timeframe.MONTHLY:
        raise ValueError("monthly level set expected")
    if weekly.timeframe is not Timeframe.WEEKLY:
        raise ValueError("weekly level set expected")

    if tolerance_pips is None:
        return ConfluenceResult(
            tolerance_pips=None,
            candidates=(),
            monthly_without_weekly=(),
            weekly_without_monthly=(),
            blocked_reasons=(ReasonCode.CONFLUENCE_TOLERANCE_UNDEFINED,),
        )

    if tolerance_pips < 0:
        raise ValueError("tolerance must not be negative")

    matches: dict[str, list[Level]] = {}
    matched_weekly: set[str] = set()
    for month_level in monthly.levels:
        hits = [
            week_level
            for week_level in weekly.levels
            if price_to_pips(abs(month_level.price - week_level.price))
            <= tolerance_pips + EPSILON_PIPS
        ]
        matches[month_level.level_id] = hits
        matched_weekly.update(level.level_id for level in hits)

    candidates: list[Candidate] = []
    monthly_without_weekly: list[Level] = []
    for month_level in monthly.levels:
        hits = matches[month_level.level_id]
        if not hits:
            monthly_without_weekly.append(month_level)
            candidates.append(
                Candidate(
                    key=standalone_monthly_key(month_level),
                    kind=CandidateKind.STANDALONE_MONTHLY,
                    monthly=month_level,
                    weekly=None,
                )
            )
            continue
        if len(hits) > 1:
            candidates.append(
                Candidate(
                    key=f"{CandidateKind.CONFLUENCE.value}|{month_level.level_id}|AMBIGUOUS",
                    kind=CandidateKind.CONFLUENCE,
                    monthly=month_level,
                    weekly=None,
                    ambiguous_weekly=tuple(level.level_id for level in hits),
                )
            )
            continue
        week_level = hits[0]
        low, high = sorted((month_level.price, week_level.price))
        candidates.append(
            Candidate(
                key=confluence_candidate_key(month_level, week_level),
                kind=CandidateKind.CONFLUENCE,
                monthly=month_level,
                weekly=week_level,
                distance_pips=price_to_pips(abs(month_level.price - week_level.price)),
                zone_low=low,
                zone_high=high,
            )
        )

    weekly_without_monthly = tuple(
        level for level in weekly.levels if level.level_id not in matched_weekly
    )
    for week_level in weekly_without_monthly:
        candidates.append(
            Candidate(
                key=standalone_weekly_key(week_level),
                kind=CandidateKind.STANDALONE_WEEKLY,
                monthly=None,
                weekly=week_level,
            )
        )

    return ConfluenceResult(
        tolerance_pips=tolerance_pips,
        candidates=tuple(candidates),
        monthly_without_weekly=tuple(monthly_without_weekly),
        weekly_without_monthly=weekly_without_monthly,
        blocked_reasons=(),
    )
