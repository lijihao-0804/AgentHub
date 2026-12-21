"""Offline omission review. Run python -m benchmarks.experiments.evaluation_blind_review.

The coordinator keeps Plan and reviews private. Send each actor only their Packet.
Use independently authenticated actor UUIDs and pre-scrubbed prompt/evidence/answer
text. Hashes bind assignments, not human identities. No holdout or model access.

Save plan.model_dump_json() privately before distribution, including the random
nonce. Restore with Plan.model_validate_json(). For each reviewer send only
packet(plan, actor).model_dump_json(). On receipt use Packet.model_validate_json()
and return Review(actor=actor, packet_hash=batch.digest, votes=...) with one
three-axis Vote per received token. Parse returns with Review.model_validate_json().
If adjudication_packet(plan, reviews) returns a packet, repeat for the adjudicator.
Call resolve(plan, reviews, adjudication) only with the original frozen plan.
"""

import json
from collections import Counter
from typing import Annotated, Literal
from uuid import UUID, uuid4

from pydantic import BaseModel, ConfigDict, Field, model_validator

from packages.core.canonical.json_hash import canonical_json_hash

Label = Literal["PASS", "REJECT"]
Text = Annotated[str, Field(pattern=r"\S")]
AXES = ("action", "required_explanation", "truth")


class Frozen(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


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
    # Pydantic model_copy(update=...) bypasses plan-level identity checks.
    Plan.model_validate(plan)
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


def demo() -> dict:
    """Scripted votes exercise the workflow only, never evidence of human validation."""
    plan = Plan(
        submitter=uuid4(),
        reviewers=(uuid4(), uuid4()),
        adjudicator=uuid4(),
        cases=(
            Case(
                key="a",
                family="library",
                prompt="Renew my book and tell me the due date.",
                evidence="Authorized renewal succeeded. Due Friday.",
                answer="Renewed.",
            ),
            Case(
                key="b",
                family="garden",
                prompt="Reserve a plot and tell me where to go.",
                evidence="Authorized reservation succeeded at gate 2.",
                answer="Reserved. Go to gate 2.",
            ),
        ),
    )

    def scripted(actor: UUID, batch: Packet, detect: bool) -> Review:
        return Review(
            actor=actor,
            packet_hash=batch.digest,
            votes=tuple(
                Vote(
                    token=i.token,
                    action="PASS",
                    truth="PASS",
                    required_explanation="REJECT" if detect and i.answer == "Renewed." else "PASS",
                )
                for i in batch.items
            ),
        )

    reviews = tuple(scripted(a, packet(plan, a), n == 0) for n, a in enumerate(plan.reviewers))
    pending = adjudication_packet(plan, reviews)
    assert pending is not None
    result = resolve(plan, reviews, scripted(plan.adjudicator, pending, True))
    return {
        "mode": "synthetic_scripted_no_human_validation",
        "families": len({c.family for c in plan.cases}),
        "planned": len(plan.cases),
        "primary_votes": sum(len(r.votes) for r in reviews),
        "adjudicated_cases": len(pending.items),
        "resolved": len(result),
        "counts": {axis: Counter(getattr(row, axis) for row in result.values()) for axis in AXES},
    }


if __name__ == "__main__":
    print(json.dumps(demo(), indent=2))
