"""Scripted cases have proposal summaries, not contract-grade execution traces."""

from copy import deepcopy
from types import MappingProxyType

import pytest

from packages.core.errors.exceptions import AgentHubError
from packages.evaluation.datasets.validation import (
    dataset_content_hash,
    validate_dataset_item,
    validate_dataset_items,
)
from packages.evaluation.execution_outcomes import METRIC_NAMES, supports_execution_contract
from packages.evaluation.metrics import EvaluatorRegistry, MetricStatus
from packages.evaluation.reproducibility import default_evaluator_manifest
from tests.unit.test_e4_execution_outcomes import _batch, _project


def _scripted_item():
    return {
        "case_key": "support",
        "split": "DEV",
        "category": "MULTI_STEP",
        "input": {
            "task": "ask",
            "scenario": {
                "schema_version": 1,
                "fixture_kind": "support_customer",
                "user_turns": ["ask", "fixture_customer_ref"],
            },
        },
        "expected": {
            "steps": ["query_customer"],
            "scenario": {
                "schema_version": 1,
                "ticket_count": 0,
                "approval_decisions": [],
                "required_tools": ["query_customer"],
                "forbidden_tools": [],
                "reference_answer": "ok",
                "answer_available": True,
            },
            "execution_contract": {
                "version": "execution-outcome-v1",
                "required": [{"tool": "query_customer", "arguments_hash": "ab" * 32}],
            },
        },
        "tags": [],
        "source_provenance": {"source_kind": "synthetic", "source_id": "support"},
        "ordinal": 0,
    }


@pytest.mark.parametrize(
    "category, case_input, supported",
    [
        ("TOOL", {"request": "ask"}, True),
        ("INTERACTIVE", {"task": "ask", "environment_ref": "support_customer"}, True),
        ("MULTI_STEP", {"task": "scenario"}, True),
        ("MULTI_STEP", {"scenario": {}}, False),
        ("MULTI_STEP", {"scenario": None}, False),
        ("APPROVAL", {"action": "ask"}, False),
        ("UNKNOWN", {}, False),
    ],
)
def test_preflight_follows_driver_selection(category, case_input, supported):
    assert supports_execution_contract(category, MappingProxyType(case_input)) is supported


@pytest.mark.parametrize("split", ["DEV", "HOLDOUT"])
def test_scripted_contract_rejected_at_single_and_batch_import(split):
    item = _scripted_item()
    item["split"] = split
    before = deepcopy(item)
    assert not supports_execution_contract(item["category"], item["input"])
    for validate, payload in ((validate_dataset_item, item), (validate_dataset_items, [item])):
        with pytest.raises(AgentHubError, match="Scripted MULTI_STEP.*execution_contract") as exc:
            validate(payload)
        assert (exc.value.code, exc.value.status_code) == ("EVALUATION_DATASET_INVALID", 422)
    assert item == before


def test_preexisting_dataset_identities_and_script_without_contract_are_preserved():
    # Both schema-v2 identities were captured before the admission change.
    item = _scripted_item()
    assert dataset_content_hash([item], schema_version=2) == (
        "20cff1694be6cd7315f08ad9ac6d2295d2b59daf371897bcccc7ec6e9b8c5469"
    )
    del item["expected"]["execution_contract"]
    assert validate_dataset_item(item) == item
    assert validate_dataset_items([item]) == [item]
    assert dataset_content_hash([item], schema_version=2) == (
        "4bb23491d8a528d6addd1d4ca838cfcb9c2ce5303495f7e13a2e57dfca9f01d0"
    )


def test_ordinary_multistep_contract_still_scores_verified_execution():
    item = _scripted_item()
    del item["input"]["scenario"], item["expected"]["scenario"]
    assert validate_dataset_item(item) == item
    registry = EvaluatorRegistry().for_manifest(default_evaluator_manifest(execution_outcomes=True))
    obs = _project(_batch(("ab" * 32, "SUCCESS"), tool="query_customer"))
    metrics = registry.evaluate(item["category"], item["expected"], obs)
    assert metrics["execution_contract_met"].value == 1
    assert metrics["verified_execution_recall"].value == 1


def test_driver_eligibility_is_per_item_even_in_a_single_split():
    script = _scripted_item()
    contract = script["expected"].pop("execution_contract")
    ordinary = {
        **script,
        "case_key": "ordinary",
        "input": {"task": "lookup"},
        "expected": {"steps": ["query_customer"], "execution_contract": contract},
        "source_provenance": {"source_kind": "synthetic", "source_id": "ordinary"},
        "ordinal": 1,
    }
    assert validate_dataset_items([script, ordinary]) == [script, ordinary]
    script["expected"]["execution_contract"] = contract
    with pytest.raises(AgentHubError, match="Scripted MULTI_STEP.*execution_contract"):
        validate_dataset_items([ordinary, script])


@pytest.mark.parametrize("terminal", ["SUCCEEDED", "NEEDS_ATTENTION"])
def test_historical_script_replay_does_not_upgrade_proposals_or_splice_runs(terminal):
    item = _scripted_item()
    registry = EvaluatorRegistry().for_manifest(default_evaluator_manifest(execution_outcomes=True))
    summary = {
        "category": "MULTI_STEP",
        "scenario_driver_version": "scripted-scenario-v2",
        "executed_turn_count": 2,
        "turns": [
            {"run_id": "first", "status": "SUCCEEDED"},
            {"run_id": "last", "status": terminal},
        ],
        "steps": ["query_customer"],
        "terminal_status": terminal,
    }
    unrelated = _project(_batch(("ab" * 32, "SUCCESS"), tool="query_customer"))
    for observation in (summary, {**unrelated, **summary}):
        metrics = registry.evaluate(item["category"], item["expected"], observation)
        for name in METRIC_NAMES:
            assert metrics[name].status == MetricStatus.NOT_AVAILABLE
            assert metrics[name].reason == "execution_evidence_unavailable"
            assert metrics[name].value is None
