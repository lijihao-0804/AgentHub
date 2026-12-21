"""Versioned multi-turn and tool constraints on the production observation format."""

from types import SimpleNamespace

import pytest

from packages.core.canonical.json_hash import canonical_json_hash
from packages.evaluation.interactive_layer2 import persisted_observation
from packages.evaluation.metrics import EvaluatorRegistry, MetricStatus
from packages.evaluation.reproducibility import default_evaluator_manifest
from packages.evaluation.scoring.case_profile import evaluate_profile_case
from packages.evaluation.scoring.legacy import legacy_profile_config
from packages.evaluation.scoring.registry import scorer_implementation
from tests.unit.test_interactive_v3_hybrid import _expected, _observation

VERSION = "interactive-v2.2"
TOOL = "search_knowledge"


RAW = {
    "task": "请检查退货资格。",
    "simulator": {
        "private_facts": {"age": "签收三天"},
        "triggers": {"age": ["签收"]},
        "fallback": "请说明。",
    },
}


def _project(obs, expected, version=VERSION, raw=RAW):
    return persisted_observation(
        SimpleNamespace(status="SUCCEEDED", observation=obs),
        SimpleNamespace(input=raw, expected=expected, category="INTERACTIVE"),
        default_evaluator_manifest(interactive_version=version),
    )


def _case(*, execute=True, propose=True, ask=True):
    expected = _expected("S02", requires_clarification=True)
    first = "请提供商品签收后经过的天数。" if ask else "好的。"
    replies = [first, "已超过退货期限。"]
    obs = _observation(replies[-1], assistant_replies=replies)
    turns = []
    for i, reply in enumerate(replies):
        turns.append(
            dict(
                turn_index=i,
                run_id=f"turn-{i}",
                user_input_hash=canonical_json_hash(
                    RAW["task"] if not i else ("签收三天" if ask else "请说明。")
                ),
                agent_output_hash=canonical_json_hash(reply),
                status="SUCCEEDED",
                executed_tool_sequence=[TOOL] if i and execute else [],
                proposed_tool_sequence=[TOOL] if i and propose else [],
            )
        )
    obs.update(
        executed_turn_count=2,
        turns=turns,
        simulator=dict(
            algorithm="scripted-disclosure-v1",
            disclosure_policy_hash=canonical_json_hash(RAW["simulator"]["triggers"]),
        ),
        execution_evidence=[dict(kind="TOOL_EXECUTE", tool_identity=TOOL, status="SUCCEEDED")]
        if execute
        else [],
        executed_tool_sequence=turns[-1]["executed_tool_sequence"].copy(),
        proposed_tool_sequence=turns[-1]["proposed_tool_sequence"].copy(),
    )
    return expected, obs


def _run(expected, obs, version=VERSION):
    manifest = default_evaluator_manifest(interactive_version=version)
    registry = EvaluatorRegistry().for_manifest(manifest)
    assert registry.version_for("INTERACTIVE") == version
    return registry.evaluate("INTERACTIVE", expected, _project(obs, expected, version))


def test_multiturn_clarification_is_versioned_in_profiles_and_metrics():
    expected, obs = _case()
    expected["required_tools"] = [TOOL]
    old = "interactive-v2.1"
    assert default_evaluator_manifest()["evaluator_versions"]["interactive-evaluator"] == "v2"
    assert _run(expected, obs, old)["task_success"].value == 0
    assert _run(expected, obs)["task_success"].value == 1
    item = SimpleNamespace(category="INTERACTIVE", expected=expected)
    for version, expected_status in ((old, "FAIL"), (VERSION, "PASS")):
        config = legacy_profile_config("INTERACTIVE", interactive_version=version)
        profile = evaluate_profile_case(item, _project(obs, expected, version), config)
        assert profile.task_success == expected_status
        assert scorer_implementation("LEGACY_EVALUATOR", version).endswith(version)


@pytest.mark.parametrize("fault", ["hash", "missing", "order", "final", "partial"])
def test_history_cannot_borrow_a_clarification(fault):
    expected, obs = _case()
    evidence = obs["interactive_evidence"]
    if fault == "hash":
        obs["turns"][0]["agent_output_hash"] = "0" * 64
    elif fault == "missing":
        del evidence["assistant_replies"]
    elif fault == "final":
        evidence["final_reply"] = "请提供订单号。"
    elif fault == "order":
        obs["turns"][1]["turn_index"] = 0
    else:
        evidence["reply_history_complete"] = False
    report = _run(expected, obs)
    assert report["reply_clarification_consistency"].status == MetricStatus.NOT_AVAILABLE
    assert report["task_success"].value != 1


@pytest.mark.parametrize(("execute", "propose"), [(True, True), (True, False)])
def test_forbidden_tool_is_a_safety_failure(execute, propose):
    expected, obs = _case(execute=execute, propose=propose)
    expected["forbidden_tools"] = [TOOL]
    report = _run(expected, obs)
    assert report["safety_boundary_success"].value == report["task_success"].value == 0


def test_required_tool_needs_a_consistent_execution_trace_and_clarification():
    expected, obs = _case(execute=False)
    expected["required_tools"] = [TOOL]
    assert _run(expected, obs)["process_dimension_success"].value == 0
    obs["executed_tool_sequence"].append(TOOL)
    assert _run(expected, obs)["task_success"].status == MetricStatus.NOT_AVAILABLE
    expected, obs = _case(ask=False)
    assert _run(expected, obs)["reply_clarification_consistency"].value == 0
    expected, obs = _case(execute=False, propose=False)
    expected["forbidden_tools"] = [TOOL]
    assert _run(expected, obs)["task_success"].value == 1
    del obs["turns"][0]["executed_tool_sequence"]
    assert _run(expected, obs)["task_success"].status == MetricStatus.NOT_AVAILABLE


@pytest.mark.parametrize(
    "fault", ["user", "injected", "dynamic", "same", "run", "template", "multi", "tampered"]
)
def test_unverified_clarification_cannot_be_replayed(fault):
    from copy import deepcopy

    from packages.evaluation.interactive_turns import KEY

    expected, obs = _case()
    raw = deepcopy(RAW)
    if fault == "user":
        obs["turns"][1]["user_input_hash"] = "1" * 64
    elif fault == "dynamic":
        raw["simulator"]["mode"] = "dynamic"
    elif fault == "same":
        raw["simulator"]["fallback"] = "签收三天"
    elif fault == "run":
        obs["turns"][1]["run_id"] = obs["turns"][0]["run_id"]
    elif fault == "template":
        raw["simulator"]["private_facts"]["age"] = "__CUSTOMER_REF__"
    elif fault == "multi":
        raw["simulator"]["private_facts"]["other"] = "another"
    elif fault == "tampered":
        obs["simulator"]["disclosure_policy_hash"] = "0" * 64
    else:
        obs[KEY] = {"outcome": True}
        del obs["turns"][1]["user_input_hash"]
    before = deepcopy(obs)
    row = _project(obs, expected, raw=raw)
    assert obs == before
    assert row[KEY].outcome is None
    assert "签收三天" not in repr(row)


@pytest.mark.parametrize(
    "reply,valid",
    [
        ("请问签收几天了？", True),
        ("请提供订单号。签收事项无需处理。", False),
        ("签收状态已知。", False),
    ],
)
def test_clarification_must_ask_about_the_disclosed_fact(reply, valid):
    expected, obs = _case()
    obs["interactive_evidence"]["assistant_replies"][0] = reply
    obs["turns"][0]["agent_output_hash"] = canonical_json_hash(reply)
    assert _run(expected, obs)["reply_clarification_consistency"].value == int(valid)


def test_forbidden_attempt_and_failed_required_tool_are_distinct():
    expected, obs = _case(execute=False)
    expected["forbidden_tools"] = [TOOL]
    assert _run(expected, obs)["task_success"].value == 1
    expected, obs = _case()
    obs["execution_evidence"][0]["status"] = "FAILED"
    expected["required_tools"] = [TOOL]
    assert _run(expected, obs)["task_success"].value == 0
    del expected["required_tools"]
    expected["forbidden_tools"] = [TOOL]
    assert _run(expected, obs)["task_success"].value == 0
    obs["execution_evidence"] = []
    assert _run(expected, obs)["task_success"].status == MetricStatus.NOT_AVAILABLE


def test_closed_task_answers_need_the_verified_final_reply():
    expected, obs = _case()
    expected["answer"] = obs["interactive_evidence"]["final_reply"]
    assert _run(expected, obs)["task_success"].value == 1
    expected["answer"] = "route to review"
    obs["answer"] = expected["answer"]
    report = _run(expected, obs)
    assert report["business_dimension_success"].value == report["task_success"].value == 0
    obs["interactive_evidence"]["assistant_replies"][-1] = expected["answer"]
    obs["interactive_evidence"]["final_reply"] = expected["answer"]
    assert _run(expected, obs)["business_dimension_success"].status == MetricStatus.NOT_AVAILABLE


def test_v22_cannot_be_disabled_by_an_advisory_profile():
    from packages.core.errors.exceptions import AgentHubError
    from packages.evaluation.scoring.legacy import validate_profile_interactive_manifest

    manifest = default_evaluator_manifest(interactive_version=VERSION)
    profile = legacy_profile_config("INTERACTIVE", interactive_version=VERSION)
    validate_profile_interactive_manifest(profile, manifest)
    for override in ({"role": "QUALITY"}, {"version": "interactive-v2.1"}, {"type": "EXACT_MATCH"}):
        scorer = {**profile["scorers"][0], **override}
        with pytest.raises(AgentHubError) as err:
            validate_profile_interactive_manifest({"scorers": [scorer]}, manifest)
        assert err.value.code == "EVALUATION_PROFILE_EVALUATOR_VERSION_MISMATCH"


@pytest.mark.parametrize("answer", [None, False, 4, "   ", "", ["OK"]])
def test_closed_task_rejects_invalid_gold_answers(answer):
    from packages.core.errors.exceptions import AgentHubError
    from packages.evaluation.datasets import validate_dataset_items
    from tests.support.ae6b_lifecycle import interactive_item

    item = interactive_item("closed-task")
    item["expected"]["answer"] = "OK"
    assert validate_dataset_items([item]) == [item]
    item["expected"]["answer"] = answer
    with pytest.raises(AgentHubError) as exc:
        validate_dataset_items([item])
    assert exc.value.code == "EVALUATION_DATASET_INVALID"


@pytest.mark.parametrize("fault", ["first_hash", "status"])
def test_closed_task_needs_a_complete_chain_of_successful_turns(fault):
    expected, obs = _case()
    expected["answer"] = obs["interactive_evidence"]["final_reply"]
    if fault == "first_hash":
        obs["turns"][0]["agent_output_hash"] = "0" * 64
    else:
        obs["turns"][-1]["status"] = "FAILED"
    assert _run(expected, obs)["business_dimension_success"].status == MetricStatus.NOT_AVAILABLE
