from dataclasses import replace
from uuid import uuid4

import pytest

from benchmarks.experiments import evaluation_blind_review as blind
from benchmarks.experiments.evaluation_reviewed_confirmation import assess, prepare
from benchmarks.experiments.independent_confirmation import synthetic_answer, tiny_plan


def actors():
    return dict(submitter=uuid4(), reviewers=(uuid4(), uuid4()), adjudicator=uuid4())


def example(digest, case, key):
    missed = key[0] == "new" and case.group == "target"
    return synthetic_answer(digest, case, key), blind.Content(
        prompt="Describe the work and next step.",
        evidence="Work done. Check label.",
        answer="Done." if missed else "Done. Check the label.",
    )


def vote(actor, packet, reject):
    return blind.Review(
        actor=actor,
        packet_hash=packet.digest,
        votes=tuple(
            blind.Vote(
                token=item.token,
                action="PASS",
                truth="PASS",
                required_explanation="REJECT" if reject and item.answer == "Done." else "PASS",
            )
            for item in packet.items
        ),
    )


def test_independent_omission_overrules_automatic_gain_once_per_family():
    batch = prepare(tiny_plan(), example, **actors())
    plan = batch.review
    reviews = tuple(
        vote(actor, blind.packet(plan, actor), bool(i)) for i, actor in enumerate(plan.reviewers)
    )
    disputed = blind.adjudication_packet(plan, reviews)
    assert len(disputed.items) == 3
    ruling = vote(plan.adjudicator, disputed, True)
    report = assess(batch, reviews, ruling)
    assert report["status"] == "NO_IMPROVEMENT"
    assert report["observed"] == 24 and not report["release_evidence"]
    risk = report["family_false_pass"]["new"]
    assert risk["required_explanation"]["reject_count"] == risk["any"]["error_pass_count"] == 1
    assert risk["truth"]["upper_95"] is None
    swapped = replace(batch.answers[0], spec_id="replaced")
    with pytest.raises(ValueError, match="differ"):
        assess(replace(batch, answers=(swapped, *batch.answers[1:])), reviews, ruling)


def test_cannot_read_unfunded_or_review_contaminated_or_unpaired_answers():
    with pytest.raises(ValueError, match="unfunded"):
        prepare(tiny_plan(119), lambda *_: pytest.fail("read before reservation"), **actors())

    def contaminated(*args):
        answer, text = example(*args)
        return replace(answer, contaminated=True), text

    with pytest.raises(ValueError, match="contaminated"):
        prepare(tiny_plan(), contaminated, **actors())

    def unmatched(digest, case, key):
        answer, text = example(digest, case, key)
        return answer, text.model_copy(update={"prompt": key[0]})

    with pytest.raises(ValueError, match="prompts"):
        prepare(tiny_plan(), unmatched, **actors())
