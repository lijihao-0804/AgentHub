"""All receipt fields here are test doubles, never release evidence."""

from uuid import uuid4

import pytest

from packages.evaluation.blind_review import Review, Vote, adjudication_packet, packet
from scripts.coach_blind import freeze, score
from tests.unit.test_coach_teaching import batch


def _plan(data):
    return freeze(
        data,
        submitter=uuid4(),
        reviewers=(uuid4(), uuid4()),
        adjudicator=uuid4(),
    )


def _mock_collector():
    data = batch()
    data["source"] = "observed"
    for row in data["variants"][0]["turns"]:
        row["provider_mode"] = "live"
    return data


def _review(assigned, actor, truth="PASS"):
    return Review(
        actor=actor,
        packet_hash=assigned.digest,
        votes=tuple(
            Vote(token=i.token, action="PASS", required_explanation="PASS", truth=truth)
            for i in assigned.items
        ),
    )


def test_reject_synthetic_or_incomplete_before_assigning():
    with pytest.raises(ValueError):
        _plan(batch())
    data = _mock_collector()
    data["variants"][0]["turns"][0]["stored_snapshot"] = True
    with pytest.raises(ValueError):
        _plan(data)


def test_two_private_packets_frozen_to_usage_and_evidence():
    data = _mock_collector()
    plan = _plan(data)
    first, second = plan.reviewers
    one, two = packet(plan, first), packet(plan, second)
    assert len(one.items) == len(two.items) == 5
    assert {i.token for i in one.items}.isdisjoint(i.token for i in two.items)
    assert "private-0" not in one.model_dump_json()
    assert sum("PRIVATE_AMBER" in i.evidence for i in one.items) == 1
    reviews = _review(one, first), _review(two, second)
    assert score(data, plan, reviews)["passed"]
    data["variants"][0]["turns"][0]["input_tokens"] += 1
    with pytest.raises(ValueError):
        score(data, plan, reviews)


def test_disagreement_requires_assigned_adjudicator():
    data = _mock_collector()
    plan = _plan(data)
    first, second = plan.reviewers
    reviews = _review(packet(plan, first), first), _review(packet(plan, second), second, "REJECT")
    with pytest.raises(ValueError):
        score(data, plan, reviews)
    disputed = adjudication_packet(plan, reviews)
    result = score(data, plan, reviews, _review(disputed, plan.adjudicator, "REJECT"))
    assert not result["passed"] and result["rejections"]["truth"] == 5
