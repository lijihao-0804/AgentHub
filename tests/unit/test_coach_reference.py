"""Synthetic contracts for private pilot comparison, never release receipts."""

from uuid import UUID, uuid4

import pytest

from packages.core.canonical.json_hash import canonical_json_hash
from packages.evaluation.blind_review import packet
from scripts.coach_reference import REFERENCE, paired_sample, prepare
from scripts.coach_teaching import cases
from tests.unit.test_coach_blind import _mock_collector


def test_reference_is_pinned_to_development_prompts():
    assert canonical_json_hash(cases("dev")) == REFERENCE["development"]
    with pytest.raises(ValueError, match="Reference evidence"):
        paired_sample(_mock_collector(), _mock_collector(), uuid4())


def test_fresh_review_rechecks_both_arms_and_cannot_reuse_a_run(monkeypatch):
    old, new = _mock_collector(), _mock_collector()
    release = UUID(REFERENCE["release"])
    for arm in (old, new):
        variant = arm["variants"][0]
        variant["release"] = str(release)
        threads = {}
        for row in variant["turns"]:
            row["thread_id"] = threads.setdefault(row["thread_id"], str(uuid4()))
            row["run_id"] = str(uuid4())
            row["release"] = str(release)
    monkeypatch.setitem(REFERENCE, "observed", canonical_json_hash(old))
    reviewers = uuid4(), uuid4()
    paired, plan = prepare(
        old, new, release, submitter=uuid4(), reviewers=reviewers, adjudicator=uuid4()
    )
    assert len(paired["variants"]) == 2
    assert len(packet(plan, reviewers[0]).items) == 10
    assert str(release) not in packet(plan, reviewers[1]).model_dump_json()
    with pytest.raises(ValueError, match="independent"):
        paired_sample(old, old, release)
    with pytest.raises(ValueError, match="Release mismatch"):
        paired_sample(old, new, uuid4())
    new["variants"][0]["turns"][0]["stored_snapshot"] = True
    with pytest.raises(ValueError, match="one observed"):
        paired_sample(old, new, release)
