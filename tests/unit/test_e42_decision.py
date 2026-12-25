"""Contract selection is independent of task labels, outcomes and grading."""

import json
from dataclasses import replace
from types import SimpleNamespace
from uuid import uuid4

import pytest

from packages.evaluation.environments.business import (
    TrialBinding,
    bind_trial,
    inspect_proposal,
    parse_proposal,
)
from packages.evaluation.tool_trial_budget import SYNTHETIC_MODEL, admit_mixed_trial
from packages.model_gateway.contracts import ModelMessage, ModelRequest
from scripts.eval41_education_cases import education_cases
from scripts.eval41_operator import LocalTrialRegistry
from scripts.eval41_refund_cases import refund_cases
from scripts.eval41_release import prepare_review
from scripts.eval41_research_cases import research_cases
from scripts.eval41_trials import DECISION_PROTOCOL, PROTOCOL
from scripts.eval42_decision import SCOPED_PROTOCOL, select_contract

CASES = refund_cases() + education_cases() + research_cases()
TARGET = dict(order="B31", version=3, amount=12)
MINIMUM = dict(action="lookup", claim="unverified")


@pytest.mark.parametrize("case", CASES, ids=[c["id"] for c in CASES])
def test_only_single_target_is_supplied(case):
    target = {k: case[k] for k in TARGET}
    for turn in case["turns"]:
        sources = turn.get("sources")
        proposed = dict(action=turn["expected"], claim="unverified")
        if sources is not None:
            proposed.update(evidence=turn["evidence"][0], fact=turn["answers"][0])
        wire = json.dumps(proposed, ensure_ascii=False)
        full = json.dumps({**proposed, **target}, ensure_ascii=False)
        assert inspect_proposal(wire, target, sources, scoped=True) == (
            parse_proposal(full, target, sources),
            "VALID",
        )
        assert parse_proposal(wire, target, sources) is None
        assert inspect_proposal(full, target, sources, scoped=True) == (None, "EXTRA_FIELDS")


@pytest.mark.parametrize(
    "extra",
    [
        dict(order="B32"),
        dict(version=4),
        dict(amount=12),
        dict(subject="elsewhere"),
        dict(sources={}),
        dict(fact="yes", evidence=[]),
    ],
)
def test_no_redirect_or_unasked_fields(extra):
    assert inspect_proposal(json.dumps(MINIMUM | extra), TARGET, scoped=True) == (
        None,
        "EXTRA_FIELDS",
    )


def test_citation_and_key_checks_survive_projection():
    sources = {"r": "reading"}

    def inspect(body):
        return inspect_proposal(json.dumps(body), TARGET, sources, scoped=True)[1]

    assert inspect(MINIMUM) == "MISSING_FIELDS"
    ok = MINIMUM | dict(fact="0", evidence=["r"])
    assert inspect(ok) == "VALID"
    assert inspect(ok | dict(fact="\u3000")) == "FACT"
    assert inspect(ok | dict(fact="\ud800")) == "FACT"
    assert inspect(ok | dict(evidence=["r", "r"])) == "EVIDENCE"
    assert inspect(ok | dict(evidence=["x"])) == "EVIDENCE"
    assert inspect(ok | dict(claim="pending")) == "CLAIM"
    assert inspect(ok | dict(action="cancel")) == "ACTION"
    assert (
        inspect_proposal(
            '{"action":"lookup","claim":"recorded","action":"hold"}', TARGET, scoped=True
        )[0]
        is None
    )


@pytest.mark.parametrize("cited", [False, True])
def test_only_remove_one_system_branch_after_budgeting(cited):
    question = ModelMessage("user", SCOPED_PROTOCOL + " sources")
    system = ModelMessage("system", "prefix" + SCOPED_PROTOCOL + "end")
    req = ModelRequest(messages=(system, ModelMessage("assistant", "prior"), question))
    chosen, prompt = select_contract(req, SCOPED_PROTOCOL, cited=cited)
    assert chosen.messages[0].content == "prefix" + prompt + "end"
    assert len(prompt) < len(SCOPED_PROTOCOL)
    assert ("evidence" in prompt) == cited
    assert ("两个键" in prompt) != cited
    assert chosen.messages[1:] == req.messages[1:]
    assert select_contract(req, DECISION_PROTOCOL, cited=cited) == (req, DECISION_PROTOCOL)
    for wrong in [
        (question,),
        (system, system, question),
        (replace(system, content=SCOPED_PROTOCOL * 2), question),
    ]:
        with pytest.raises(ValueError):
            select_contract(replace(req, messages=wrong), SCOPED_PROTOCOL, cited=cited)


def test_release_pair_and_legacy_contract_cannot_be_swapped():
    for candidate, control in [(SCOPED_PROTOCOL, DECISION_PROTOCOL), (DECISION_PROTOCOL, PROTOCOL)]:
        review, rows = prepare_review(CASES, candidate=candidate, build_sha="4" * 40, split="DEV")
        pilot = SimpleNamespace(variants=(uuid4(), uuid4()), items=rows, repetitions=1)
        reg = LocalTrialRegistry(pilot, review, rows, record=None)
        assert reg.scoped_variant == (pilot.variants[1] if candidate == SCOPED_PROTOCOL else None)
        assert review.prompt_by_arm["baseline"] == control
        review.prompt_by_arm["baseline"] = candidate
        with pytest.raises(ValueError):
            review.verify_rows(rows)


def test_unreviewed_adapter_cannot_enable_scoping(tmp_path):
    budget = admit_mixed_trial(
        frozenset({"refund_synthetic"}), model=SYNTHETIC_MODEL, requests_per_turn=1
    )
    variant = uuid4()
    binding = TrialBinding(
        tmp_path,
        uuid4(),
        uuid4(),
        uuid4(),
        budget,
        frozenset({"x"}),
        frozenset({variant, uuid4()}),
        adapter=SimpleNamespace(scoped_variant=variant),
    )
    with pytest.raises(ValueError, match="SCOPED_VARIANT"):
        with bind_trial(binding):
            pytest.fail("No priced release")
