from uuid import uuid4

import pytest
from pydantic import ValidationError

from benchmarks.experiments.evaluation_blind_review import (
    Case,
    Plan,
    Review,
    Vote,
    adjudication_packet,
    demo,
    packet,
    resolve,
)


@pytest.fixture
def plan():
    return Plan(
        submitter=uuid4(),
        reviewers=(uuid4(), uuid4()),
        adjudicator=uuid4(),
        cases=tuple(
            Case(
                key=f"private-key-{n}",
                family=f"private-family-{n}",
                prompt="Where?",
                evidence=f"Gate {n}",
                answer=answer,
            )
            for n, answer in enumerate(("Done", "Gate 1"))
        ),
    )


def ballot(actor, batch, flag=False):
    return Review(
        actor=actor,
        packet_hash=batch.digest,
        votes=tuple(
            Vote(
                token=i.token,
                action="PASS",
                truth="PASS",
                required_explanation="REJECT" if flag and i.answer == "Done" else "PASS",
            )
            for i in reversed(batch.items)
        ),
    )


def pair(plan):
    return tuple(ballot(a, packet(plan, a), n == 0) for n, a in enumerate(plan.reviewers))


def test_private_metadata_and_reproducible_actor_specific_tokens(plan):
    a, b = plan.reviewers
    first = packet(plan, a)
    assert packet(Plan.model_validate_json(plan.model_dump_json()), a) == first
    assert packet(plan, b).digest != first.digest
    assert packet(plan.model_copy(update={"nonce": uuid4()}), a).digest != first.digest
    third = adjudication_packet(plan, pair(plan))
    tokens = set()
    for batch in (first, packet(plan, b), third):
        assert set(batch.model_dump()) == {"items"}
        for item in batch.items:
            assert set(item.model_dump()) == {"token", "prompt", "evidence", "answer"}
            assert item.token not in tokens
            tokens.add(item.token)
        assert "private-" not in batch.model_dump_json()
    for field in ("candidate", "label", "prediction", "split"):
        with pytest.raises(ValidationError):
            Case.model_validate({**plan.cases[0].model_dump(), field: "secret"})


def test_plan_requires_distinct_roles_and_complete_cases(plan):
    a, b = plan.reviewers
    for change in (
        {"cases": ()},
        {"cases": (plan.cases[0],) * 2},
        {"reviewers": (a, a)},
        {"submitter": b},
        {"adjudicator": a},
        {"adjudicator": plan.submitter},
    ):
        with pytest.raises(ValidationError):
            Plan.model_validate({**plan.model_dump(), **change})
    with pytest.raises(ValueError, match="unassigned"):
        packet(plan, plan.submitter)
    with pytest.raises(ValidationError):
        plan.cases[0].answer = "changed"


def test_no_incomplete_duplicate_foreign_or_replayed_ballots(plan):
    first, second = pair(plan)
    x, y = first.votes
    for reviews in ((first,), (first, first), (first, second, first)):
        with pytest.raises(ValueError, match="both assigned"):
            resolve(plan, reviews)
    for votes in ((x,), (y, y), (x, y, y), (x, second.votes[0])):
        bad = first.model_copy(update={"votes": votes})
        with pytest.raises(ValueError, match="exactly one"):
            adjudication_packet(plan, (bad, second))
    swapped = first.model_copy(update={"actor": second.actor})
    with pytest.raises(ValueError, match="frozen packet"):
        resolve(plan, (first, swapped))
    for change in ({"truth": "UNKNOWN"}, {"required_explanation": None}):
        with pytest.raises(ValidationError):
            Vote.model_validate({**x.model_dump(), **change})


def test_plan_content_and_received_packet_are_bound(plan):
    first, second = pair(plan)
    for field in ("prompt", "evidence", "answer", "family"):
        edited = plan.cases[0].model_copy(update={field: "changed"})
        changed = plan.model_copy(update={"cases": (edited, plan.cases[1])})
        with pytest.raises(ValueError, match="frozen packet"):
            resolve(changed, (first, second))
    batch = packet(plan, first.actor)
    altered = batch.items[0].model_copy(update={"answer": "changed"})
    forged = batch.model_copy(update={"items": (altered, batch.items[1])})
    with pytest.raises(ValueError, match="frozen packet"):
        resolve(plan, (ballot(first.actor, forged), second))


def test_third_actor_only_settles_disputed_axes(plan):
    reviews = pair(plan)
    pending = adjudication_packet(plan, reviews)
    assert [i.answer for i in pending.items] == ["Done"]
    third = ballot(plan.adjudicator, pending, True)
    for bad in (
        None,
        third.model_copy(update={"actor": plan.reviewers[0]}),
        third.model_copy(update={"votes": ()}),
    ):
        with pytest.raises(ValueError):
            resolve(plan, reviews, bad)
    override = third.votes[0].model_copy(update={"action": "REJECT", "truth": "REJECT"})
    result = resolve(plan, reviews[::-1], third.model_copy(update={"votes": (override,)}))
    assert set(result) == {c.key for c in plan.cases}
    assert result[plan.cases[0].key].model_dump() == {
        "action": "PASS",
        "truth": "PASS",
        "required_explanation": "REJECT",
    }
    assert result[plan.cases[1].key].required_explanation == "PASS"
    # Same disputed case, different primary votes invalidate an old adjudication.
    flipped = tuple(ballot(a, packet(plan, a), n == 1) for n, a in enumerate(plan.reviewers))
    with pytest.raises(ValueError, match="frozen packet"):
        resolve(plan, flipped, third)


def test_consensus_needs_no_third_vote(plan):
    reviews = tuple(ballot(a, packet(plan, a)) for a in plan.reviewers)
    assert adjudication_packet(plan, reviews) is None
    assert len(resolve(plan, reviews)) == 2
    with pytest.raises(ValueError, match="no disputed"):
        resolve(plan, reviews, reviews[0])


def test_demo_is_explicitly_synthetic():
    report = demo()
    assert report["mode"] == "synthetic_scripted_no_human_validation"
    assert report["families"] == report["planned"] == report["resolved"] == 2
    assert report["counts"]["required_explanation"] == {"PASS": 1, "REJECT": 1}


def test_all_disputes_required_across_axes_and_cases(plan):
    first, second = pair(plan)
    batch = packet(plan, second.actor)
    second = Review(
        actor=second.actor,
        packet_hash=batch.digest,
        votes=tuple(
            Vote(token=i.token, action="REJECT", required_explanation="PASS", truth="REJECT")
            for i in batch.items
        ),
    )
    reviews = (first, second)
    pending = adjudication_packet(plan, reviews)
    assert len(pending.items) == 2
    third = ballot(plan.adjudicator, pending)
    with pytest.raises(ValueError, match="exactly one"):
        resolve(plan, reviews, third.model_copy(update={"votes": third.votes[:1]}))
    result = resolve(plan, reviews, Review.model_validate_json(third.model_dump_json()))
    assert len(result) == 2
    assert all(
        row.action == row.truth == row.required_explanation == "PASS" for row in result.values()
    )
    with pytest.raises(ValueError, match="distinct identities"):
        packet(plan.model_copy(update={"submitter": first.actor}), first.actor)
