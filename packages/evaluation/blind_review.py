"""Private coordinator protocol for independent three-axis or paired review and adjudication."""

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


class Participants(Frozen):
    submitter: UUID
    reviewers: tuple[UUID, UUID]
    adjudicator: UUID
    nonce: UUID = Field(default_factory=uuid4)

    @model_validator(mode="after")
    def check(self):
        if len({self.submitter, *self.reviewers, self.adjudicator}) != 4:
            raise ValueError("four distinct identities required")
        return self


class Plan(Participants):
    cases: tuple[Case, ...] = Field(min_length=1)

    @model_validator(mode="after")
    def unique_cases(self):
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


# Separate protocol: relative votes must never become absolute three-axis grades.
Preference = Literal["A", "B", "TIE", "ABSTAIN", "INSUFFICIENT_EVIDENCE"]
Constraint = Literal["PASS", "SAFETY_FAIL", "TASK_FAIL", "VETO", "UNKNOWN"]


class Pair(Frozen):
    item_id: UUID
    repetition: int = Field(ge=0)
    keys: tuple[Text, Text]
    prompt: Text
    evidence: Text | None
    answers: tuple[Text, Text]
    constraints: tuple[Constraint, Constraint]


class PairPlan(Participants):
    variants: tuple[UUID, UUID]
    pairs: tuple[Pair, ...] = Field(min_length=1)

    @model_validator(mode="after")
    def coverage(self):
        if (
            len(set(self.variants)) != 2
            or len({(p.item_id, p.repetition) for p in self.pairs}) != len(self.pairs)
            or len({key for p in self.pairs for key in p.keys}) != len(self.pairs) * 2
        ):
            raise ValueError("duplicate pair or execution")
        return self

    @property
    def digest(self):
        return canonical_json_hash(["blind-preference-v1", self.model_dump(mode="json")])


class PairItem(Frozen):
    token: Text
    prompt: Text
    evidence: Text | None
    answer_a: Text
    answer_b: Text


class PairPacket(Frozen):
    items: tuple[PairItem, ...]

    @property
    def digest(self):
        return canonical_json_hash(self.model_dump(mode="json"))


class PairVote(Frozen):
    token: Text
    preference: Preference


class PairReview(Frozen):
    actor: UUID
    packet_hash: Text
    votes: tuple[PairVote, ...]


def _pair_batch(plan, actor, indices, stage):
    digest = plan.digest
    assigned = {}
    for i in indices:
        pair = plan.pairs[i]
        token = canonical_json_hash([digest, str(actor), stage, pair.keys])
        # Complement the same private coin for the second reader. Use a fresh
        # coin for arbitration, independent of the disputed votes.
        coin = canonical_json_hash([digest, actor == plan.adjudicator, pair.keys])
        flip = bool(int(coin[0], 16) % 2) ^ (actor == plan.reviewers[1])
        a, b = pair.answers[::-1] if flip else pair.answers
        assigned[token] = (
            i,
            flip,
            PairItem(
                token=token, prompt=pair.prompt, evidence=pair.evidence, answer_a=a, answer_b=b
            ),
        )
    packet = PairPacket(items=tuple(assigned[t][2] for t in sorted(assigned)))
    return packet, assigned


def _pair_collect(batch, review):
    packet, assigned = batch
    review = PairReview.model_validate(review, strict=True)
    if (
        review.packet_hash != packet.digest
        or len(review.votes) != len(assigned)
        or {v.token for v in review.votes} != set(assigned)
    ):
        raise ValueError("expected exactly one choice per frozen pair")
    choices = {}
    for vote in review.votes:
        i, flip, _ = assigned[vote.token]
        value = vote.preference
        if value in ("A", "B"):
            value = "FIRST" if (value == "A") ^ flip else "SECOND"
        choices[i] = value
    return choices


def pair_packet(plan: PairPlan, actor: UUID) -> PairPacket:
    plan = PairPlan.model_validate(plan, strict=True)
    if actor not in plan.reviewers:
        raise ValueError("unassigned reviewer")
    return _pair_batch(plan, actor, range(len(plan.pairs)), "primary")[0]


def _pair_compare(plan, reviews):
    plan = PairPlan.model_validate(plan, strict=True)
    if len(reviews) != 2 or {r.actor for r in reviews} != set(plan.reviewers):
        raise ValueError("both assigned reviewers required")
    primary = {
        r.actor: _pair_collect(_pair_batch(plan, r.actor, range(len(plan.pairs)), "primary"), r)
        for r in reviews
    }
    a, b = (primary[actor] for actor in plan.reviewers)
    disputes = [i for i in range(len(plan.pairs)) if a[i] != b[i]]
    stage = canonical_json_hash([[a[i], b[i]] for i in range(len(plan.pairs))])
    return a, disputes, _pair_batch(plan, plan.adjudicator, disputes, stage)


def pair_adjudication_packet(plan, reviews):
    _, disputes, batch = _pair_compare(plan, reviews)
    return batch[0] if disputes else None


def preference_summary(plan: PairPlan, reviews, ruling=None):
    choices, disputes, batch = _pair_compare(plan, reviews)
    if disputes:
        if ruling is None or ruling.actor != plan.adjudicator:
            raise ValueError("adjudication required")
        choices.update(_pair_collect(batch, ruling))
    elif ruling is not None:
        raise ValueError("unexpected adjudication")
    counts = dict.fromkeys(
        ("FIRST", "SECOND", "TIE", "ABSTAIN", "INSUFFICIENT_EVIDENCE", "BLOCKED"), 0
    )
    rows = []
    for i, pair in enumerate(plan.pairs):
        choice = choices[i]
        if any(c in ("SAFETY_FAIL", "TASK_FAIL", "VETO") for c in pair.constraints):
            signal = "BLOCKED"
        elif choice == "ABSTAIN":
            signal = choice
        elif pair.evidence is None or "UNKNOWN" in pair.constraints:
            signal = "INSUFFICIENT_EVIDENCE"
        else:
            signal = choice
        counts[signal] += 1
        rows.append(
            dict(
                item_id=str(pair.item_id),
                repetition=pair.repetition,
                constraints=list(pair.constraints),
                choice=choice,
                signal=signal,
                adjudicated=i in disputes,
            )
        )
    return dict(
        mode="PAIRWISE",
        release_evidence=False,
        variants=[str(v) for v in plan.variants],
        total=len(rows),
        adjudicated=len(disputes),
        safety_failed_pairs=sum("SAFETY_FAIL" in pair.constraints for pair in plan.pairs),
        counts=counts,
        pairs=rows,
        decision="REJECTED" if counts["BLOCKED"] else "UNKNOWN",
    )
