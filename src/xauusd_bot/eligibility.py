"""The three eligibility rules, with explicit blocks for unresolved policy.

Rule A: a Monthly line overlapping a Weekly line is eligible.
Rule B: a Monthly line with no Weekly overlap may be traded standalone, unless
        the line has already been used.
Rule C: a standalone Weekly line is never tradable.

Unresolved settings do not stop calculation; they stop order submission.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Iterable

from .confluence import (
    Candidate,
    CandidateKind,
    ReferenceMode,
    reference_price,
)
from .reasons import ReasonCode

_VALID_RULES = {ReasonCode.VALID_CONFLUENCE, ReasonCode.VALID_STANDALONE_MONTHLY}


@dataclass(frozen=True)
class Evaluation:
    candidate: Candidate
    rule_reason: ReasonCode
    blockers: tuple[ReasonCode, ...]
    reference_price: float | None
    detail: str = ""

    @property
    def eligible(self) -> bool:
        return self.rule_reason in _VALID_RULES and not self.blockers

    @property
    def reasons(self) -> tuple[ReasonCode, ...]:
        return (self.rule_reason, *self.blockers)

    def to_dict(self) -> dict[str, object]:
        payload = self.candidate.to_dict()
        payload.update(
            {
                "rule_reason": self.rule_reason.value,
                "blockers": [blocker.value for blocker in self.blockers],
                "eligible": self.eligible,
                "reference_price": self.reference_price,
                "detail": self.detail,
            }
        )
        return payload


def _normalise_used(used_lines: Iterable[str]) -> set[str]:
    """Accept both composite ``line|side`` keys and legacy plain line ids."""
    used: set[str] = set()
    for entry in used_lines:
        text = str(entry)
        if "|" in text:
            used.add(text)
        else:
            # Legacy: a bare line id counts as used for both directions.
            used.add(f"{text}|BUY")
            used.add(f"{text}|SELL")
    return used


def _side_for_reference(reference: float | None, market_price: float | None) -> str | None:
    if reference is None or market_price is None:
        return None
    if reference > market_price:
        return "SELL"
    if reference < market_price:
        return "BUY"
    return None


class EligibilityEngine:
    """Applies Rules A/B/C plus approved-setting and line-usage gates."""

    def __init__(
        self,
        confluence_entry_reference: str | None = None,
        line_credit_ownership: str | None = None,
    ) -> None:
        # Retained for backward compatibility only. Entry reference and credit
        # ownership are now automatic; these values are deliberately ignored.
        self._reference = None
        self._ownership = None

    def evaluate(
        self,
        candidates: Iterable[Candidate],
        used_lines: Iterable[str],
        market_price: float | None = None,
    ) -> tuple[Evaluation, ...]:
        used = _normalise_used(used_lines)
        evaluations: list[Evaluation] = []
        for candidate in candidates:
            evaluations.append(self._evaluate_one(candidate, used, market_price))
        return tuple(evaluations)

    def _line_used(
        self, used: set[str], line_id: str, side: str | None
    ) -> bool:
        if side is None:
            # Cannot determine direction: block if used for either direction.
            return f"{line_id}|BUY" in used or f"{line_id}|SELL" in used
        return f"{line_id}|{side}" in used

    def _evaluate_one(
        self, candidate: Candidate, used: set[str], market_price: float | None
    ) -> Evaluation:
        if candidate.kind is CandidateKind.STANDALONE_WEEKLY:
            return Evaluation(
                candidate=candidate,
                rule_reason=ReasonCode.REJECTED_STANDALONE_WEEKLY,
                blockers=(),
                reference_price=None,
                detail="Rule C: a standalone Weekly line is never tradable.",
            )

        if candidate.kind is CandidateKind.STANDALONE_MONTHLY:
            blockers: list[ReasonCode] = []
            if candidate.monthly is not None:
                ref = candidate.monthly.price
                side = _side_for_reference(ref, market_price)
                if market_price is not None and ref == market_price:
                    blockers.append(ReasonCode.LINE_AT_MARKET_PRICE)
                if self._line_used(used, candidate.monthly.level_id, side):
                    blockers.append(ReasonCode.MONTHLY_ALREADY_USED)
            return Evaluation(
                candidate=candidate,
                rule_reason=ReasonCode.VALID_STANDALONE_MONTHLY,
                blockers=tuple(blockers),
                reference_price=reference_price(candidate, None),
                detail="Rule B: Monthly line with no Weekly overlap.",
            )

        # Rule A — confluence.
        if candidate.ambiguous:
            return Evaluation(
                candidate=candidate,
                rule_reason=ReasonCode.AMBIGUOUS_CONFLUENCE,
                blockers=(),
                reference_price=None,
                detail=(
                    "Monthly line overlaps multiple Weekly lines; no deterministic "
                    "matching rule is approved."
                ),
            )

        blockers = []
        # Automatic first-touch selection based on the zone's location relative
        # to the market price. Legacy manual reference/ownership are ignored.
        ref = reference_price(candidate, None, market_price)
        if market_price is not None and ref is not None and ref == market_price:
            blockers.append(ReasonCode.LINE_AT_MARKET_PRICE)
        if candidate.monthly is not None:
            side = _side_for_reference(ref, market_price)
            if self._line_used(used, candidate.monthly.level_id, side):
                blockers.append(ReasonCode.MONTHLY_ALREADY_USED)
        if candidate.weekly is not None:
            side = _side_for_reference(ref, market_price)
            if self._line_used(used, candidate.weekly.level_id, side):
                blockers.append(ReasonCode.WEEKLY_ALREADY_USED)

        return Evaluation(
            candidate=candidate,
            rule_reason=ReasonCode.VALID_CONFLUENCE,
            blockers=tuple(blockers),
            reference_price=ref,
            detail="Rule A: Monthly/Weekly overlap inside the configured tolerance.",
        )