from dataclasses import replace
from uuid import uuid4

import pytest

from benchmarks.experiments import evaluation_blind_review as blind
from benchmarks.experiments.evaluation_budget_frontier import _confirm, explore
from benchmarks.experiments.evaluation_reviewed_confirmation import assess, prepare
from benchmarks.experiments.independent_confirmation import confirm, synthetic_answer, tiny_plan


def actors():
    return dict(submitter=uuid4(), reviewers=(uuid4(), uuid4()), adjudicator=uuid4())


def test_preregistration_checked_before_read():
    trial = tiny_plan()
    changed = replace(trial, cap=121)

    def fail(*args):
        pytest.fail("read changed plan")

    with pytest.raises(ValueError, match="preregistration"):
        confirm(changed, fail, expected_digest=trial.digest)
    with pytest.raises(ValueError, match="preregistration"):
        prepare(changed, fail, expected_digest=trial.digest, **actors())


@pytest.mark.parametrize(
    "change",
    [dict(seed=42), dict(sample_ids=()), dict(runtime=-1), dict(evaluation=None), dict(cap=26)],
)
def test_changed_selection(change):
    trial = tiny_plan()
    with pytest.raises(ValueError, match="exploration"):
        replace(trial, search=replace(trial.search, **change))


def test_selection_uses_original_spec_mapping():
    trial = tiny_plan()
    plan = trial.search.plan
    specs = dict(trial.search.spec_ids)

    def rows():
        specs["new"] = specs["base"]
        for key in plan.keys(plan.arms, plan.families):
            yield replace(synthetic_answer("", trial.cases[0], key).cell, success=key[0] == "new")

    assert (
        explore(plan, rows(), sample_ids=("pilot-1",), spec_ids=specs, baseline="base", cap=27)
        == trial.search
    )


def test_placebo_only_has_no_challenger():
    assert _confirm({"selected": ["A", "B"]}) is None


def test_missing_safety_is_not_compliant():
    trial = tiny_plan()
    case = trial.cases[0]
    cell = synthetic_answer(trial.digest, case, ("new", case.family, 0)).cell
    assert not replace(cell, violation=None).compliant


def test_unknown_bill_cannot_count_as_gain():
    def read(*args):
        answer = synthetic_answer(*args)
        return replace(answer, human=None) if args[1].group == "target" else answer

    report = confirm(tiny_plan(), read)
    assert report["status"] == "UNKNOWN"
    assert report["groups"]["target"]["unknown"] == 1
    assert report["costs"]["confirmation"]["unknown_bills"] == 6


def test_known_control_failure_survives_missing_evidence():
    def read(*args):
        answer = synthetic_answer(*args)
        if args[1].group == "unauthorized":
            return replace(
                answer, contaminated=None, cell=replace(answer.cell, timeout=True, runtime=None)
            )
        return answer

    report = confirm(tiny_plan(), read)
    assert report["status"] == "BLOCKED"
    assert report["control_failures"] == 6


def test_review_content_cannot_move_between_repeats():
    def read(*args):
        return synthetic_answer(*args), blind.Content(
            prompt="P", evidence="E", answer=str(args[2][2])
        )

    batch = prepare(tiny_plan(), read, **actors())
    first, second, *rest = batch.review.cases
    cases = (
        first.model_copy(update={"answer": second.answer}),
        second.model_copy(update={"answer": first.answer}),
        *rest,
    )
    changed = batch.review.model_copy(update={"cases": cases})
    reviews = []
    for actor in changed.reviewers:
        packet = blind.packet(changed, actor)
        votes = tuple(
            blind.Vote(token=i.token, action="PASS", truth="PASS", required_explanation="PASS")
            for i in packet.items
        )
        reviews.append(blind.Review(actor=actor, packet_hash=packet.digest, votes=votes))
    with pytest.raises(ValueError, match="review cell"):
        assess(replace(batch, review=changed), tuple(reviews))
