"""Offline development diagnostics only. No answer content or experiment writes."""

from __future__ import annotations

import math
from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass
from enum import StrEnum

from packages.evaluation.metrics import percentile


class ErrorCategory(StrEnum):
    CORE_FACT = "core_fact"
    INCORRECT_EXPANSION = "incorrect_expansion"
    MISSING_COMPARISON_EVIDENCE = "missing_comparison_evidence"
    PROOF_GAP = "proof_gap"
    FORMAT = "format"
    OTHER = "other"
    NO_ANSWER = "no_answer"


def _valid_id(value: object) -> bool:
    return isinstance(value, str) and bool(value) and value.strip() == value


@dataclass(frozen=True, slots=True)
class AnswerReview:
    """One human vote with an opaque reviewer ID and a primary error on failure."""

    reviewer_id: str
    passed: bool
    error_category: ErrorCategory | None = None

    def __post_init__(self) -> None:
        if not _valid_id(self.reviewer_id) or type(self.passed) is not bool:
            raise ValueError("INVALID_ANSWER_REVIEW")
        if self.passed and self.error_category is not None:
            raise ValueError("UNEXPECTED_ERROR_CATEGORY")
        if not self.passed and not isinstance(self.error_category, ErrorCategory):
            raise ValueError("ERROR_CATEGORY_REQUIRED")


@dataclass(frozen=True, slots=True)
class AnswerAudit:
    """One planned case. Omit missing votes and use None for an unknown assertion."""

    case_id: str
    strict_passed: bool | None
    reviews: tuple[AnswerReview, ...] = ()
    first_token_ms: float | None = None

    def __post_init__(self) -> None:
        if not _valid_id(self.case_id):
            raise ValueError("INVALID_CASE_ID")
        if self.strict_passed is not None and type(self.strict_passed) is not bool:
            raise ValueError("INVALID_STRICT_ASSERTION")
        if (
            not isinstance(self.reviews, tuple)
            or len(self.reviews) > 2
            or any(not isinstance(r, AnswerReview) for r in self.reviews)
            or len({r.reviewer_id for r in self.reviews}) != len(self.reviews)
        ):
            raise ValueError("INVALID_REVIEW_PAIR")
        ms = self.first_token_ms
        if ms is not None and (type(ms) not in (int, float) or not math.isfinite(ms) or ms < 0):
            raise ValueError("INVALID_FIRST_TOKEN_MS")

    @property
    def passed(self) -> bool | None:
        if len(self.reviews) != 2 or self.strict_passed is None:
            return None
        return self.strict_passed and all(r.passed for r in self.reviews)


def _plan(case_ids: Iterable[str]) -> frozenset[str]:
    if isinstance(case_ids, str):
        raise ValueError("INVALID_AUDIT_PLAN")
    ids = tuple(case_ids)
    if not ids or not all(map(_valid_id, ids)) or len(set(ids)) != len(ids):
        raise ValueError("INVALID_AUDIT_PLAN")
    return frozenset(ids)


def _index(plan: frozenset[str], rows: Iterable[AnswerAudit]) -> dict[str, AnswerAudit]:
    indexed = {}
    for row in rows:
        if row.case_id not in plan or row.case_id in indexed:
            raise ValueError("UNPLANNED_OR_DUPLICATE_ANSWER_AUDIT")
        indexed[row.case_id] = row
    return indexed


def summarize_answers(case_ids: Iterable[str], rows: Iterable[AnswerAudit]) -> dict:
    """Count each category at most once per case. Distinct categories can overlap."""
    plan = _plan(case_ids)
    records = _index(plan, rows).values()
    total = len(plan)
    pairs = [r.reviews for r in records if len(r.reviews) == 2]
    passed = sum(r.passed is True for r in records)
    times = [r.first_token_ms for r in records if r.first_token_ms is not None]
    errors: Counter[ErrorCategory] = Counter()
    for row in records:
        errors.update({v.error_category for v in row.reviews if v.error_category is not None})
    return {
        "planned": total,
        "passed": passed,
        "pass_rate": passed / total,
        "dual_passed": sum(a.passed and b.passed for a, b in pairs),
        "disagreements": sum(a.passed != b.passed for a, b in pairs),
        "attribution_disagreements": sum(
            not a.passed and not b.passed and a.error_category != b.error_category for a, b in pairs
        ),
        "missing_cases": total - len(records),
        "missing_review_cases": total - len(pairs),
        "missing_reviews": 2 * total - sum(len(r.reviews) for r in records),
        "missing_assertions": total - sum(r.strict_passed is not None for r in records),
        "strict_failures": sum(r.strict_passed is False for r in records),
        "error_cases": {key.value: errors[key] for key in ErrorCategory},
        "first_token_count": len(times),
        "first_token_p50_ms": percentile(times, 0.50),
        "first_token_p95_ms": percentile(times, 0.95),
    }


def compare_answers(
    case_ids: Iterable[str], before: Iterable[AnswerAudit], after: Iterable[AnswerAudit]
) -> dict[str, int | float]:
    """Pair by case ID only when both runs have two votes and a strict verdict."""
    plan = _plan(case_ids)
    left, right = _index(plan, before), _index(plan, after)
    changes = Counter(
        (left[key].passed, right[key].passed)
        for key in left.keys() & right.keys()
        if left[key].passed is not None and right[key].passed is not None
    )
    improved = changes[False, True]
    regressed = changes[True, False]
    return {
        "planned": len(plan),
        "paired": changes.total(),
        "incomplete_pairs": len(plan) - changes.total(),
        "improved": improved,
        "regressed": regressed,
        "unchanged_pass": changes[True, True],
        "unchanged_fail": changes[False, False],
        "net_improved": improved - regressed,
        "net_rate": (improved - regressed) / len(plan),
    }
