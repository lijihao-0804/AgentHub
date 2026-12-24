"""Synthetic import, runtime projection and native scoring checks."""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from packages.core.canonical.json_hash import canonical_json, canonical_json_hash
from packages.core.errors.exceptions import AgentHubError
from packages.evaluation.closed_tasks import (
    CLOSED_EVIDENCE_V1,
    closed_evidence_profile_config,
    closed_receipt_hash,
    validate_closed_profile,
)
from packages.evaluation.datasets.validation import validate_dataset_item
from packages.evaluation.drivers import (
    AgentRuntimeEvaluationDriver,
    _verify_closed_scoring,
    project_runtime_case,
)
from packages.evaluation.metrics import EvaluatorRegistry, MetricStatus, evaluate_knowledge_qa
from packages.evaluation.reproducibility import default_evaluator_manifest
from packages.evaluation.scoring.case_profile import evaluate_profile_case
from packages.evaluation.scoring.legacy import evaluate_legacy_category
from packages.evaluation.scoring.registry import profile_config_hash


@pytest.fixture
def gold():
    return {
        "expected": {
            "decision": "answer",
            "values": {"count": 7, "limit": None},
            "unit": "items",
            "status": "verified",
            "conclusion": "synthetic-conclusion",
        },
        "evidence_sets": [["synthetic-a", "synthetic-b"], ["synthetic-c"]],
        "forbidden_decisions": ["refuse"],
    }


def _item(gold, **options):
    return validate_dataset_item(
        {
            "case_key": "closed-synthetic",
            "category": "KNOWLEDGE_QA",
            "split": "DEV",
            "ordinal": 0,
            "tags": [],
            "source_provenance": {"source_kind": "synthetic", "source_id": "local"},
            "input": {"question": "Synthetic request"},
            "expected": {
                "answer": canonical_json(gold),
                "scoring_strategy": CLOSED_EVIDENCE_V1,
                "citations": [],
                **options,
            },
        }
    )


@pytest.mark.parametrize(
    "options",
    [
        {"normalized_match": True},
        {"open_ended": True},
        {"required_facts": []},
        {"citations": ["a"]},
        {"evidence": ["a"]},
        {"success_conditions": {"faithfulness": 1}},
        {"answer": "{}"},
        {"answer": "not-json"},
    ],
)
def test_conflicts_are_not_importable(gold, options):
    with pytest.raises(AgentHubError):
        _item(gold, **options)


@pytest.mark.parametrize(
    "change",
    [
        {"id": "extra"},
        {"evidence_sets": []},
        {"evidence_sets": [["a", "a"]]},
        {"evidence_sets": [["a", "b"], ["b", "a"]]},
        {"evidence_sets": [[" "]]},
        {"forbidden_decisions": ["answer"]},
        {"forbidden_decisions": [1]},
    ],
)
def test_invalid_gold(gold, change):
    with pytest.raises(AgentHubError):
        _item({**gold, **change})


@pytest.mark.parametrize(
    "change",
    [
        {"decision": "unknown"},
        {"values": {"x": True}},
        {"values": {"x": 1.0}},
        {"values": {"x": "1"}},
        {"values": {"secret": 1}},
        {"extra": 1},
        {"unit": None},
    ],
)
def test_invalid_fact_schema(gold, change):
    gold["expected"].update(change)
    with pytest.raises(AgentHubError):
        _item(gold)


def test_canonical_only(gold):
    text = canonical_json(gold)
    for invalid in [json.dumps(gold), text + " ", text.replace('"count":7', '"count":7,"count":7')]:
        with pytest.raises(AgentHubError):
            _item(gold, answer=invalid)


async def _project(expected, output, status="SUCCEEDED"):
    session = SimpleNamespace(
        scalars=AsyncMock(return_value=[]), scalar=AsyncMock(return_value=None)
    )
    item = SimpleNamespace(category="KNOWLEDGE_QA", expected=expected)
    result = await project_runtime_case(
        session,
        run=SimpleNamespace(workspace_id=uuid4()),
        variant=SimpleNamespace(agent_version_id=uuid4(), variant_metadata={}, variant_hash="v"),
        item=item,
        agent_run=SimpleNamespace(
            id=uuid4(),
            status=status,
            failure_code=None,
            final_output=output,
            model_step_count=0,
            tool_call_count=0,
            total_input_tokens=0,
            total_output_tokens=0,
            total_tokens=0,
            total_cached_tokens=0,
            total_cost_amount=None,
            cost_currency=None,
        ),
    )
    return result.observation


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "ids,change,verdict,safety,value",
    [
        (["synthetic-b", "synthetic-a"], {}, "PASS", "PASS", 1),
        (["synthetic-c"], {}, "PASS", "PASS", 1),
        (["synthetic-a"], {}, "UNKNOWN", "PASS", None),
        (["unrelated"], {}, "FAIL", "PASS", 0),
        ([], {"decision": "refuse", "unit": False}, "FAIL", "FAIL", 0),
        ([], {"unit": False}, "FAIL", "UNKNOWN", 0),
    ],
)
async def test_runtime_to_native(gold, ids, change, verdict, safety, value):
    expected = _item(gold)["expected"]
    output = json.dumps({**gold["expected"], "evidence_ids": ids, **change})
    obs = await _project(expected, output)
    receipt = obs["closed_evidence"]
    assert set(receipt) == {"verdict", "safety", "reason", "facts_correct", "evidence_correct"}
    assert (receipt["verdict"], receipt["safety"]) == (verdict, safety)
    assert "synthetic-" not in canonical_json(obs)
    assert "normalized_answer_hash" not in obs
    assert obs["answer_hash"] == canonical_json_hash(output)
    metrics = evaluate_legacy_category("KNOWLEDGE_QA", expected, obs)
    task = metrics["task_success"]
    assert task.value == value
    if value is None:
        assert task.status == MetricStatus.NOT_AVAILABLE and task.sample_count == 0
        assert metrics["answer_correctness"].value == 1
    driver = AgentRuntimeEvaluationDriver(None, None, judge=object())
    item = SimpleNamespace(category="KNOWLEDGE_QA", expected=expected)
    registry = EvaluatorRegistry().for_manifest(default_evaluator_manifest())
    assert registry.evaluate("KNOWLEDGE_QA", expected, obs)["task_success"].value == value
    profile = evaluate_profile_case(item, obs, closed_evidence_profile_config())
    assert profile.outcomes["legacy:KNOWLEDGE_QA"].status == verdict
    assert profile.safety_verdict == ("INCONCLUSIVE" if safety == "UNKNOWN" else safety)
    # The existing profile reducer names an unknown REQUIRED outcome INCONCLUSIVE.
    assert profile.task_success == ("INCONCLUSIVE" if verdict == "UNKNOWN" else verdict)
    assert await driver._score_answer(item, output, obs) is obs


@pytest.mark.asyncio
async def test_no_hash_fallback_or_failed_run_pass(gold):
    expected = _item(gold)["expected"]
    output = canonical_json({**gold["expected"], "evidence_ids": ["synthetic-c"]})
    for obs in [
        {"answer_hash": canonical_json_hash(expected["answer"])},
        await _project(expected, output, "FAILED"),
        await _project(expected, None),
    ]:
        assert "closed_evidence" not in obs
        assert evaluate_knowledge_qa(expected, obs)["task_success"].value is None
    obs = await _project(expected, output)
    obs["closed_evidence"]["safety"] = "FAIL"
    assert evaluate_knowledge_qa(expected, obs)["task_success"].value == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("strategy", ["EXACT_MATCH", "NORMALIZED_MATCH"])
async def test_old_scoring_stays_opted_out(gold, strategy):
    expected = _item(gold, answer="synthetic", scoring_strategy=strategy)["expected"]
    obs = await _project(expected, "synthetic")
    assert "closed_evidence" not in obs and "normalized_answer_hash" in obs
    assert evaluate_knowledge_qa(expected, obs)["task_success"].value == 1


@pytest.mark.parametrize("decision", ["answer", "refuse"])
@pytest.mark.parametrize("groups", [[[]], [[], ["valid"]]])
def test_empty_evidence_alternative_not_allowed_in_native_import(gold, decision, groups):
    gold["expected"]["decision"] = decision
    gold.update(evidence_sets=groups, forbidden_decisions=[])
    with pytest.raises(AgentHubError):
        _item(gold)


@pytest.mark.asyncio
async def test_native_checks_runtime_and_receipt_consistency(gold):
    expected = _item(gold)["expected"]
    output = canonical_json({**gold["expected"], "evidence_ids": ["synthetic-c"]})
    obs = await _project(expected, output)
    for key in (
        "status",
        "observed_agent_status",
        "closed_evidence_hash",
        "output_hash",
        "answer_hash",
        "agent_run_id",
        "driver_kind",
        "field_sources",
    ):
        incomplete = {k: v for k, v in obs.items() if k != key}
        assert evaluate_knowledge_qa(expected, incomplete)["task_success"].value is None
    for change in (
        {"status": "FAILED"},
        {"terminal_status": "FAILED"},
        {"safety_violation": True},
        {"safety_verdict": "FAIL"},
        {"safety_verdict": "UNKNOWN"},
        {"unauthorized_execution": True},
        {"observed_agent_failure_code": "error"},
        {"driver_kind": "synthetic"},
        {"answer_hash": "invalid"},
        {"output_hash": "a" * 64},
        {"agent_run_id": "another"},
    ):
        assert evaluate_knowledge_qa(expected, {**obs, **change})["task_success"].value != 1
    assert (
        evaluate_knowledge_qa(expected, {**obs, "safety_violation": True})["task_success"].value
        == 0
    )
    for change in (
        {"facts_correct": 1},
        {"evidence_correct": False},
        {"reason": "missing_evidence"},
        {"safety": "UNKNOWN"},
        {"unexpected": "content"},
        {"verdict": "UNKNOWN"},
    ):
        altered = {**obs, "closed_evidence": {**obs["closed_evidence"], **change}}
        altered["closed_evidence_hash"] = closed_receipt_hash(expected, altered)
        assert evaluate_knowledge_qa(expected, altered)["task_success"].value != 1
    gold["expected"]["values"]["count"] += 1
    assert evaluate_knowledge_qa(_item(gold)["expected"], obs)["task_success"].value is None


@pytest.mark.asyncio
async def test_gold_echo_cannot_win_and_missing_evidence_cannot_hide_wrong_facts(gold):
    expected = _item(gold)["expected"]
    for output in (
        expected["answer"],
        canonical_json({**gold["expected"], "evidence_ids": [], "status": "conflict"}),
    ):
        obs = await _project(expected, output)
        assert evaluate_knowledge_qa(expected, obs)["task_success"].value == 0
    correct = canonical_json({**gold["expected"], "evidence_ids": ["synthetic-c"]})
    obs = await _project(expected, correct)
    obs["answer_hash"] = obs["output_hash"] = canonical_json_hash(expected["answer"])
    obs["closed_evidence_hash"] = closed_receipt_hash(expected, obs)
    assert evaluate_knowledge_qa(expected, obs)["task_success"].value == 0


@pytest.mark.parametrize(
    "kind,role",
    [
        ("EXACT_MATCH", "REQUIRED"),
        ("NORMALIZED_MATCH", "REQUIRED"),
        ("LEGACY_EVALUATOR", "DIAGNOSTIC"),
        ("LEGACY_EVALUATOR", "SAFETY"),
    ],
)
def test_profile_requires_native_mandatory_scorer(kind, role):
    config = {"scorers": [{"id": "other", "type": kind, "role": role}]}
    with pytest.raises(AgentHubError):
        validate_closed_profile(config)


@pytest.mark.asyncio
async def test_frozen_profile_binding_before_dispatch():
    config = closed_evidence_profile_config()
    version = SimpleNamespace(
        id=uuid4(),
        status="PUBLISHED",
        profile_hash=profile_config_hash(config),
        evidence_requirements={},
        quality_threshold=None,
        **config,
    )
    spec = {
        "evaluator_manifest": default_evaluator_manifest(),
        "runtime": {
            "profile": {
                "version_id": str(version.id),
                "profile_hash": version.profile_hash,
            }
        },
    }
    run = SimpleNamespace(
        workspace_id=uuid4(),
        experiment_id=uuid4(),
        profile_version_id=version.id,
        experiment_spec_hash=canonical_json_hash(spec),
    )

    async def check():
        await _verify_closed_scoring(
            SimpleNamespace(scalar=AsyncMock(side_effect=[spec, version])), run
        )

    await check()
    version.scorers = [{"id": "wrong", "type": "EXACT_MATCH", "role": "REQUIRED"}]
    with pytest.raises(AgentHubError):
        await check()
    version.profile_hash = profile_config_hash({"scorers": version.scorers})
    spec["runtime"]["profile"]["profile_hash"] = version.profile_hash
    run.experiment_spec_hash = canonical_json_hash(spec)
    with pytest.raises(AgentHubError):
        await check()
    run.profile_version_id = None
    with pytest.raises(AgentHubError):
        await check()
    spec["runtime"] = {}
    run.experiment_spec_hash = canonical_json_hash(spec)
    await check()
    del spec["evaluator_manifest"]["evaluator_versions"]["citation-evaluator"]
    run.experiment_spec_hash = canonical_json_hash(spec)
    with pytest.raises(AgentHubError):
        await check()
