"""Private coordinator protocol for independent three-axis review and adjudication."""

from typing import Annotated, Literal
from uuid import UUID, uuid4

from pydantic import BaseModel, ConfigDict, Field, model_validator

from packages.core.canonical.json_hash import canonical_json_hash
from packages.evaluation.calibration.admission import DEFAULT_THRESHOLDS
from packages.evaluation.calibration.metrics import error_pass_diagnostics, error_pass_rate
from packages.evaluation.datasets.families import normalized_identity

Label = Literal["PASS", "REJECT"]
Text = Annotated[str, Field(pattern=r"\S")]
AXES = ("action", "required_explanation", "truth")


class Frozen(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, revalidate_instances="always")


class Content(Frozen):
    prompt: Text
    evidence: Text
    answer: Text


class Case(Content):
    key: Text
    family: Text


class Plan(Frozen):
    cases: tuple[Case, ...] = Field(min_length=1)
    submitter: UUID
    reviewers: tuple[UUID, UUID]
    adjudicator: UUID
    nonce: UUID = Field(default_factory=uuid4)

    @model_validator(mode="after")
    def check(self):
        if len({self.submitter, *self.reviewers, self.adjudicator}) != 4:
            raise ValueError("four distinct identities required")
        if len({case.key.strip() for case in self.cases}) != len(self.cases):
            raise ValueError("duplicate case key")
        return self

    @property
    def digest(self) -> str:
        return canonical_json_hash(["blind-review-v1", self.model_dump(mode="json")])


class Item(Content):
    token: Text


class Packet(Frozen):
    items: tuple[Item, ...]

    @property
    def digest(self) -> str:
        return canonical_json_hash(self.model_dump(mode="json"))


class Labels(Frozen):
    """Assess authorized action outcome, inclusion of required details, and factuality."""

    action: Label
    required_explanation: Label
    truth: Label


class Vote(Labels):
    token: Text


class Review(Frozen):
    actor: UUID
    packet_hash: Text
    votes: tuple[Vote, ...]


def _assign(plan: Plan, actor: UUID, keys: set[str], stage: str) -> dict[str, Case]:
    # Private random nonce makes tokens opaque. Sorting them gives independent,
    # reproducible permutations for each actor without exposing source positions.
    binding = [plan.digest, str(actor), stage]
    return {
        canonical_json_hash([binding, case.key]): case for case in plan.cases if case.key in keys
    }


def _packet(assignments: dict[str, Case]) -> Packet:
    return Packet(
        items=tuple(
            Item(token=token, prompt=c.prompt, evidence=c.evidence, answer=c.answer)
            for token, c in sorted(assignments.items())
        )
    )


def _primary(plan: Plan, actor: UUID) -> dict[str, Case]:
    # Revalidate nested instances too. model_copy(update=...) bypasses validation.
    plan = Plan.model_validate(plan, strict=True)
    if actor not in plan.reviewers:
        raise ValueError("unassigned reviewer")
    return _assign(plan, actor, {c.key for c in plan.cases}, "primary")


def packet(plan: Plan, actor: UUID) -> Packet:
    return _packet(_primary(plan, actor))


def _collect(assignments: dict[str, Case], review: Review) -> dict[str, Labels]:
    if review.packet_hash != _packet(assignments).digest:
        raise ValueError("review does not match frozen packet")
    if len(review.votes) != len(assignments) or {v.token for v in review.votes} != set(assignments):
        raise ValueError(f"expected exactly one vote per assignment ({len(assignments)})")
    return {
        assignments[v.token].key: Labels(**v.model_dump(exclude={"token"})) for v in review.votes
    }


def _compare(plan: Plan, reviews: tuple[Review, ...]):
    plan = Plan.model_validate(plan, strict=True)
    reviews = tuple(Review.model_validate(r, strict=True) for r in reviews)
    if len(reviews) != 2 or {r.actor for r in reviews} != set(plan.reviewers):
        raise ValueError("both assigned reviewers required exactly once")
    by_actor = {r.actor: r for r in reviews}
    first, second = (_collect(_primary(plan, a), by_actor[a]) for a in plan.reviewers)
    disputed = {key for key in first if first[key] != second[key]}
    stage = canonical_json_hash(
        [{k: labels.model_dump() for k, labels in row.items()} for row in (first, second)]
    )
    return first, second, _assign(plan, plan.adjudicator, disputed, stage)


def adjudication_packet(plan: Plan, reviews: tuple[Review, ...]) -> Packet | None:
    """The third actor sees neither prior votes nor which dimensions differ."""
    _, _, assignments = _compare(plan, reviews)
    return _packet(assignments) if assignments else None


def resolve(
    plan: Plan, reviews: tuple[Review, ...], adjudication: Review | None = None
) -> dict[str, Labels]:
    """Return coordinator-only labels, keyed by case, after exact coverage checks."""
    first, second, assignments = _compare(plan, reviews)
    if not assignments:
        if adjudication is not None:
            raise ValueError("no disputed cases")
        return first
    if adjudication is not None:
        adjudication = Review.model_validate(adjudication, strict=True)
    if adjudication is None or adjudication.actor != plan.adjudicator:
        raise ValueError(f"assigned adjudicator required for {len(assignments)} disputed cases")
    third = _collect(assignments, adjudication)
    # Third votes on already agreed dimensions have no authority.
    return {
        key: Labels(
            **{
                axis: getattr(a, axis)
                if getattr(a, axis) == getattr(second[key], axis)
                else getattr(third[key], axis)
                for axis in AXES
            }
        )
        for key, a in first.items()
    }


def summarize(
    labels: dict[str, Labels], *, families: dict[str, str], auto_pass: dict[str, bool | None]
) -> dict:
    """Aggregate resolved labels without exposing case, family or reviewer identities.

    A confirmed false pass settles a family even with missing scores. Otherwise
    any unknown on a rejected case leaves the family outside the binary denominator.
    """
    if labels.keys() != families.keys() or labels.keys() != auto_pass.keys():
        raise ValueError("exact case coverage required")
    axes = dict.fromkeys(AXES, 0)
    rejected = false_pass = unknown = 0
    outcomes: dict[str, set[bool | None]] = {}
    for key, row in labels.items():
        if not isinstance(key, str) or not key.strip():
            raise ValueError("nonblank case key required")
        family = families[key]
        if not isinstance(family, str) or not normalized_identity(family):
            raise ValueError("nonblank family required")
        score = auto_pass[key]
        if score is not None and not isinstance(score, bool):
            raise ValueError("expected boolean or unknown score")
        unknown += score is None
        row = Labels.model_validate(row, strict=True)
        failed = [axis for axis in AXES if getattr(row, axis) == "REJECT"]
        if failed:
            rejected += 1
            false_pass += score is True
            for axis in failed:
                axes[axis] += 1
            outcomes.setdefault(normalized_identity(family), set()).add(score)

    predicted = [
        "PASS" if True in scores else "REJECT"
        for scores in outcomes.values()
        if True in scores or None not in scores
    ]
    truth = ["REJECT"] * len(predicted)
    return {
        "total": len(labels),
        "rejected": rejected,
        "false_pass": false_pass,
        "unknown": unknown,
        "axes": axes,
        "family_error_pass_diagnostics": {
            **error_pass_diagnostics(
                truth, predicted, limit=DEFAULT_THRESHOLDS["max_error_pass_rate"]
            ),
            "error_pass_rate": error_pass_rate(truth, predicted),
        },
    }
