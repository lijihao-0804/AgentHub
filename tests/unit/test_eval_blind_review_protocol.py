from uuid import UUID, uuid4

import pytest

from benchmarks.experiments import evaluation_blind_review as legacy
from packages.evaluation import blind_review as br


@pytest.fixture
def plan():
    return br.Plan(
        cases=(br.Case(key="k", family="f", prompt="p", evidence="e", answer="a"),),
        submitter=UUID(int=1),
        reviewers=(UUID(int=2), UUID(int=3)),
        adjudicator=UUID(int=4),
        nonce=UUID(int=5),
    )


def ballot(actor, batch, **changes):
    fields = dict.fromkeys(br.AXES, "PASS") | changes
    return br.Review(
        actor=actor,
        packet_hash=batch.digest,
        votes=(br.Vote(token=batch.items[0].token, **fields),),
    )


def test_v1_compatibility(plan):
    assert legacy.Plan is br.Plan
    assert legacy.resolve is br.resolve
    assert plan.digest == "17fa602344a55e311691fcfa35f296ee1452ba5bac716926506e16be32178a2a"
    batch = legacy.packet(plan, plan.reviewers[0])
    assert batch.digest == "b3b7b8391f2155039d7a39b008aa878e4dea9b4036591a6009ce5be8c4e5698b"
    with pytest.raises(ValueError):
        br.packet(plan, plan.adjudicator)
    bad = plan.cases[0].model_copy(update={"evidence": " "})
    with pytest.raises(ValueError):
        br.packet(plan.model_copy(update={"cases": (bad,)}), plan.reviewers[0])


@pytest.mark.parametrize("change", [{"truth": "INVALID"}, {"token": []}, {"extra": True}])
def test_nested_tampering_and_consensus_protection(plan, change):
    a, b = plan.reviewers
    first = ballot(a, br.packet(plan, a), action="REJECT")
    second = ballot(b, br.packet(plan, b), action="REJECT", truth="REJECT")
    pair = (first, second)
    pending = br.adjudication_packet(plan, pair)
    third = ballot(plan.adjudicator, pending, required_explanation="REJECT")
    assert br.resolve(plan, pair, third)["k"] == br.Labels(
        action="REJECT", required_explanation="PASS", truth="PASS"
    )

    def corrupt(review):
        vote = review.votes[0].model_copy(update=change)
        return review.model_copy(update={"votes": (vote,)})

    with pytest.raises(ValueError):
        br.adjudication_packet(plan, (corrupt(first), second))
    with pytest.raises(ValueError):
        br.resolve(plan, pair, corrupt(third))


def test_aggregate_family_outcomes():
    reject = br.Labels(action="REJECT", required_explanation="PASS", truth="REJECT")
    passed = br.Labels(**dict.fromkeys(br.AXES, "PASS"))
    result = br.summarize(
        dict.fromkeys("abcdef", reject) | {"g": passed},
        families=dict(zip("abcdefg", ("F", " f ", "F", "x", "x", "y", "z"), strict=True)),
        auto_pass=dict(zip("abcdefg", (True, True, None, False, None, False, None), strict=True)),
    )
    diag = result.pop("family_error_pass_diagnostics")
    assert result == {
        "total": 7,
        "rejected": 6,
        "false_pass": 2,
        "unknown": 3,
        "axes": {"action": 6, "required_explanation": 0, "truth": 6},
    }
    assert diag["reject_count"] == 2
    assert diag["error_pass_count"] == 1
    assert diag["error_pass_rate"] == 0.5
    unknown = br.summarize({"k": reject}, families={"k": "f"}, auto_pass={"k": None})
    assert unknown["family_error_pass_diagnostics"]["upper_95"] is None


@pytest.mark.parametrize(
    "families,scores",
    [
        ({}, {"k": True}),
        ({"k": "f"}, {}),
        ({"k": " "}, {"k": None}),
        ({"k": "f"}, {"k": 1}),
        ({"k": "f"}, {"k": False, "extra": False}),
    ],
)
def test_invalid_summary_inputs(families, scores):
    with pytest.raises(ValueError):
        br.summarize(
            {"k": br.Labels(**dict.fromkeys(br.AXES, "PASS"))}, families=families, auto_pass=scores
        )


@pytest.mark.parametrize(
    "automatic,decision", [(None, "UNKNOWN"), (False, "REJECTED"), (True, "ACCEPTED")]
)
def test_dev_combined_decision_preserves_unknown_and_veto(monkeypatch, automatic, decision):
    from types import SimpleNamespace

    from packages.evaluation import blind_review as protocol
    from packages.evaluation.run_reviews import _finish

    labels = protocol.Labels(action="PASS", truth="PASS", required_explanation="PASS")
    monkeypatch.setattr(protocol, "resolve", lambda *args: {"case": labels})
    record = SimpleNamespace()
    _finish(
        record,
        SimpleNamespace(cases=[SimpleNamespace(key="case", family="one")]),
        {"case": automatic},
        False,
        (),
    )
    assert record.summary["decision"] == decision
    assert record.summary["human_decision"] == "ACCEPTED"
    assert record.summary["family_error_pass_diagnostics"] is None
    assert record.summary["release_evidence"] is False


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "field,value", [("split", "HOLDOUT"), ("purpose", "RELEASE"), ("status", "RUNNING")]
)
async def test_non_dev_or_incomplete_run_never_reads_answers(field, value):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from packages.evaluation.run_reviews import RunReviewService

    session = AsyncMock()
    run = SimpleNamespace(split="DEV", purpose="DEVELOPMENT", status="SUCCEEDED")
    setattr(run, field, value)
    service = RunReviewService(session, uuid4(), uuid4())
    assert not await service._can_start(run)
    session.execute.assert_not_called()
