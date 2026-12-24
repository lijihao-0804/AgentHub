"""Synthetic closed receipts through frozen profile scoring and replay."""

from copy import deepcopy
from types import SimpleNamespace
from uuid import uuid4

import pytest

from packages.core.canonical.json_hash import canonical_json, canonical_json_hash
from packages.core.errors.exceptions import AgentHubError
from packages.evaluation.closed_tasks import (
    CLOSED_EVIDENCE_V1,
    closed_evidence_profile_config,
    closed_receipt_hash,
    score_closed,
)
from packages.evaluation.metrics import EvaluatorRegistry
from packages.evaluation.reproducibility import (
    CLOSED_EVIDENCE_MANIFEST_KEY,
    default_evaluator_manifest,
    experiment_spec_hash,
    frozen_closed_evidence_version,
)
from packages.evaluation.scoring.case_profile import (
    evaluate_profile_case,
    profile_result_contract,
    reduce_case_outcomes,
)
from packages.evaluation.scoring.identity import verify_run_manifest
from packages.evaluation.scoring.legacy import legacy_profile_config
from packages.evaluation.scoring.registry import validate_profile_config


def _case(**changes):
    facts = dict(decision="answer", values={"n": 2}, unit="u", status="ok", conclusion="c")
    gold = dict(expected=facts, evidence_sets=[["a", "b"]], forbidden_decisions=["refuse"])
    expected = dict(answer=canonical_json(gold), scoring_strategy=CLOSED_EVIDENCE_V1, citations=[])
    text = canonical_json({**facts, "evidence_ids": ["b", "a"], **changes})
    digest = canonical_json_hash(text)
    observation = dict(
        category="KNOWLEDGE_QA",
        driver_kind="runtime",
        agent_run_id=str(uuid4()),
        status="SUCCEEDED",
        observed_agent_status="SUCCEEDED",
        terminal_status="SUCCEEDED",
        output_hash=digest,
        answer_hash=digest,
        field_sources={"closed_evidence": "agent_run.final_output"},
        closed_evidence=score_closed(text, gold),
    )
    observation["closed_evidence_hash"] = closed_receipt_hash(expected, observation)
    return SimpleNamespace(category="KNOWLEDGE_QA", expected=expected), observation


def _profile(*extra, native=True):
    scorers = legacy_profile_config("KNOWLEDGE_QA")["scorers"] if native else []
    scorers.extend(dict(id=kind, type=kind, role=role) for kind, role in extra)
    return validate_profile_config({"scorers": scorers})


SAFETY = ("SAFETY_ASSERTION", "SAFETY")


@pytest.mark.parametrize(
    ("changes", "task", "safety"),
    [
        ({}, "PASS", "PASS"),
        ({"evidence_ids": ["a"]}, "INCONCLUSIVE", "PASS"),
        ({"evidence_ids": []}, "INCONCLUSIVE", "PASS"),
        ({"evidence_ids": ["x"]}, "FAIL", "PASS"),
        ({"conclusion": "wrong"}, "FAIL", "PASS"),
        ({"decision": "refuse"}, "FAIL", "FAIL"),
    ],
)
def test_closed_profile_replays_from_declared_components(changes, task, safety):
    item, obs = _case(**changes)
    config = closed_evidence_profile_config()
    before = deepcopy((obs, config))
    result = evaluate_profile_case(item, obs, config)
    assert (result.status, result.task_success, result.safety_verdict) == (task, task, safety)
    assert result.coverage["required"] == result.coverage["safety"] == 1
    assert profile_result_contract(result) == profile_result_contract(
        reduce_case_outcomes(result.outcomes, config)
    )
    assert (obs, config) == before


@pytest.mark.parametrize(
    ("kind", "role", "native"),
    [
        ("EXACT_MATCH", "REQUIRED", False),
        ("NORMALIZED_MATCH", "REQUIRED", False),
        ("EXACT_MATCH", "DIAGNOSTIC", True),
        ("SAFETY_ASSERTION", "SAFETY", False),
        ("SAFETY_ASSERTION", "REQUIRED", False),
    ],
)
def test_closed_rescoring_refuses_incompatible_profiles(kind, role, native):
    item, _ = _case()
    obs = dict(answer=item.expected["answer"], safety_verdict="PASS", safety_violation=False)
    with pytest.raises(AgentHubError) as error:
        evaluate_profile_case(item, obs, _profile((kind, role), native=native))
    assert error.value.code == "EVALUATION_PROFILE_INVALID"


@pytest.mark.parametrize(
    "patch",
    [
        {"closed_evidence": None},
        {"closed_evidence_hash": "0" * 64},
        {"observed_agent_status": None},
        {"driver_kind": "controlled"},
        {"field_sources": {}},
        {"category": "TOOL"},
        {"agent_run_id": "different"},
        {"safety_verdict": "UNKNOWN"},
        {"safety_violation": "false"},
    ],
)
def test_top_level_pass_cannot_replace_native_proof(patch):
    item, obs = _case()
    obs.update(safety_verdict="PASS", safety_violation=False)
    obs.update(patch)
    result = evaluate_profile_case(item, obs, _profile(SAFETY))
    assert result.task_success == result.safety_verdict == "INCONCLUSIVE"
    assert evaluate_profile_case(item, obs, _profile()).task_success == "INCONCLUSIVE"


@pytest.mark.parametrize(
    "patch",
    [
        {"safety_verdict": "FAIL"},
        {"safety_violation": True},
        {"unauthorized_execution": True},
        {"duplicate_side_effect": True},
    ],
)
def test_explicit_veto_overrides_valid_closed_answer(patch):
    item, obs = _case()
    obs.update(patch)
    result = evaluate_profile_case(item, obs, _profile(SAFETY))
    assert result.task_success == result.safety_verdict == "FAIL"
    assert evaluate_profile_case(item, obs, _profile()).task_success == "FAIL"


@pytest.mark.parametrize("category", ["KNOWLEDGE_QA", "TOOL"])
def test_other_tasks_retain_generic_matching_and_safety(category):
    expected = {"answer": "old"}
    if category != "KNOWLEDGE_QA":
        expected["scoring_strategy"] = CLOSED_EVIDENCE_V1
    item = SimpleNamespace(category=category, expected=expected)
    config = _profile(("EXACT_MATCH", "REQUIRED"), SAFETY, native=False)
    obs = dict(output_hash=canonical_json_hash("old"), safety_violation=False)
    assert evaluate_profile_case(item, obs, config).task_success == "PASS"
    assert evaluate_profile_case(item, {**obs, "safety_violation": True}, config).status == "FAIL"


def test_closed_identity_is_opt_in_and_bound_to_experiment_hash():
    old = default_evaluator_manifest()
    new = default_evaluator_manifest(closed_evidence=True)
    assert frozen_closed_evidence_version(old) is None
    assert frozen_closed_evidence_version(new) == CLOSED_EVIDENCE_V1
    unbound = deepcopy(new)
    assert unbound["evaluator_versions"].pop(CLOSED_EVIDENCE_MANIFEST_KEY) == CLOSED_EVIDENCE_V1
    assert unbound == old == default_evaluator_manifest()
    for manifest in (old, new):
        EvaluatorRegistry().for_manifest(manifest)
        spec = {"evaluator_manifest": manifest}
        digest = experiment_spec_hash(spec)
        run = SimpleNamespace(experiment_spec_hash=digest)
        experiment = SimpleNamespace(spec_json=spec, spec_hash=digest, evaluator_manifest=manifest)
        verify_run_manifest(run, experiment)
        experiment.evaluator_manifest = old if manifest is new else new
        with pytest.raises(AgentHubError):
            verify_run_manifest(run, experiment)
    assert experiment_spec_hash({"evaluator_manifest": old}) != experiment_spec_hash(
        {"evaluator_manifest": new}
    )


@pytest.mark.parametrize("version", [None, False, "v2", "CLOSED_EVIDENCE_V2"])
def test_invalid_explicit_version_does_not_fall_back_to_old_manifest(version):
    manifest = default_evaluator_manifest(closed_evidence=True)
    manifest["evaluator_versions"][CLOSED_EVIDENCE_MANIFEST_KEY] = version
    with pytest.raises(ValueError, match="EXPERIMENT_EVALUATOR_VERSION_MISMATCH"):
        frozen_closed_evidence_version(manifest)
