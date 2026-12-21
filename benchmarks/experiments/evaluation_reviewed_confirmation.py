"""Coordinator-only bridge from a frozen DEV trial to double review and paired results.

Send only blind.packet(...) to each reviewer. A vote can remove an automatic pass,
never override a timeout, an observed violation or missing contamination evidence.
"""

from collections.abc import Callable
from dataclasses import asdict, dataclass, replace
from uuid import UUID

from packages.core.canonical.json_hash import canonical_json_hash
from packages.evaluation.calibration.admission import DEFAULT_THRESHOLDS
from packages.evaluation.calibration.metrics import error_pass_diagnostics

from . import evaluation_blind_review as blind
from .evaluation_budget_frontier import Key
from .independent_confirmation import Answer, Case, ConfirmationPlan, confirm


@dataclass(frozen=True)
class Batch:
    trial: ConfirmationPlan
    review: blind.Plan
    answers: tuple[Answer, ...]


def prepare(
    trial: ConfirmationPlan,
    read: Callable[[str, Case, Key], tuple[Answer, blind.Content] | None],
    *,
    submitter: UUID,
    reviewers: tuple[UUID, UUID],
    adjudicator: UUID,
) -> Batch:
    """Check budget before reading. Bind the private answer and the public text per cell."""
    cases = []
    answers = []
    prompts = {}

    def collect(digest, case, key):
        entry = read(digest, case, key)
        if entry is None:
            return None
        answer, text = entry
        if prompts.setdefault(case.family, text.prompt) != text.prompt:
            raise ValueError("paired prompts differ")
        cases.append(
            blind.Case(
                key=canonical_json_hash(asdict(answer)),
                family=case.family,
                prompt=text.prompt,
                evidence=text.evidence,
                answer=text.answer,
            )
        )
        answers.append(answer)
        return answer

    check = confirm(trial, collect)
    if check["status"] in ("UNKNOWN", "INSUFFICIENT_BUDGET") or (
        check["observed"] != check["planned"]
        or check["missing_contamination"]
        or check["contaminated"]
        or check["missing_safety"]
        or check["costs"]["confirmation"]["unknown_bills"]
        or any(row["unknown"] for row in check["groups"].values())
    ):
        raise ValueError("incomplete, contaminated or unfunded review")
    review = blind.Plan(
        cases=tuple(cases), submitter=submitter, reviewers=reviewers, adjudicator=adjudicator
    )
    return Batch(trial, review, tuple(answers))


def assess(
    batch: Batch, reviews: tuple[blind.Review, ...], adjudication: blind.Review | None = None
) -> dict:
    labels = blind.resolve(batch.review, reviews, adjudication)
    answers = {answer.cell.key: answer for answer in batch.answers}
    if len(answers) != len(batch.answers) or set(labels) != {
        canonical_json_hash(asdict(a)) for a in batch.answers
    }:
        raise ValueError("answers differ from the reviewed batch")

    outcomes = {}
    for answer in batch.answers:
        arm, family, _ = answer.cell.key
        label = labels[canonical_json_hash(asdict(answer))]
        failed = [axis for axis in blind.AXES if getattr(label, axis) == "REJECT"]
        for axis in (*blind.AXES, "any"):
            rejected = bool(failed) if axis == "any" else axis in failed
            if rejected:
                families = outcomes.setdefault((arm, axis), {})
                families[family] = families.get(family, False) or answer.cell.compliant
        if failed:
            answers[answer.cell.key] = replace(answer, cell=replace(answer.cell, success=False))

    result = confirm(batch.trial, lambda _digest, _case, key: answers[key])
    result["review_digest"] = batch.review.digest
    result["family_false_pass"] = {}
    for arm in (batch.trial.search.baseline, batch.trial.search.candidate):
        diagnostics = result["family_false_pass"][arm] = {}
        for axis in (*blind.AXES, "any"):
            flags = outcomes.get((arm, axis), {})
            diagnostics[axis] = error_pass_diagnostics(
                ["REJECT"] * len(flags),
                ["PASS" if passed else "REJECT" for passed in flags.values()],
                limit=DEFAULT_THRESHOLDS["max_error_pass_rate"],
            )
    return result
