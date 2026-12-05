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


class EligibilityEngine:
    """Applies Rules A/B/C plus approved-setting and line-usage gates."""

    def __init__(
        self,
        confluence_entry_reference: str | None,
        line_credit_ownership: str | None,
    ) -> None:
        self._reference = (
            ReferenceMode(str(confluence_entry_reference).lower())
            if confluence_entry_reference is not None
            else None
        )
        self._ownership = line_credit_ownership

    def evaluate(
        self, candidates: Iterable[Candidate], used_lines: Iterable[str]
    ) -> tuple[Evaluation, ...]:
        used = set(used_lines)
        evaluations: list[Evaluation] = []
        for candidate in candidates:
            evaluations.append(self._evaluate_one(candidate, used))
        return tuple(evaluations)

    def _evaluate_one(self, candidate: Candidate, used: set[str]) -> Evaluation:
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
            if candidate.monthly is not None and candidate.monthly.level_id in used:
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
        if candidate.monthly is not None and candidate.monthly.level_id in used:
            blockers.append(ReasonCode.MONTHLY_ALREADY_USED)
        if candidate.weekly is not None and candidate.weekly.level_id in used:
            blockers.append(ReasonCode.WEEKLY_ALREADY_USED)
        if self._ownership is None:
            blockers.append(ReasonCode.CONFLUENCE_OWNERSHIP_UNDEFINED)

        ref = reference_price(candidate, self._reference)
        if ref is None:
            blockers.append(ReasonCode.CONFLUENCE_ENTRY_REFERENCE_UNDEFINED)

        return Evaluation(
            candidate=candidate,
            rule_reason=ReasonCode.VALID_CONFLUENCE,
            blockers=tuple(blockers),
            reference_price=ref,
            detail="Rule A: Monthly/Weekly overlap inside the configured tolerance.",
        )
