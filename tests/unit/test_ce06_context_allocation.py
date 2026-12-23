import json
from dataclasses import astuple
from types import SimpleNamespace
from uuid import uuid4

import pytest

from packages.agent_runtime.context_allocation import (
    allocation_telemetry,
    new_publish_budget,
    resolve_allocation,
)
from packages.agent_runtime.context_budget import (
    ContextBudgetConfig,
    ContextBudgetPolicy,
    ContextMessage,
)
from packages.agent_runtime.context_budget import (
    ContextCategory as C,
)
from packages.core.errors.exceptions import AgentHubError
from packages.model_gateway.contracts import ModelMessage
from scripts.calibrate_context_allocation import calibration_report


def policy(profile="rag_v1", **kwargs):
    return ContextBudgetPolicy(
        profiles=[
            SimpleNamespace(max_context_tokens=128000, max_tokens=1000),
            SimpleNamespace(max_context_tokens=12000, max_tokens=2000),
        ],
        config=ContextBudgetConfig(allocation_profile=profile, **kwargs),
        estimator=SimpleNamespace(estimate=len),
    )


def msg(category, text, group=None):
    role = "system" if category is C.MEMORY else "user"
    return ContextMessage(ModelMessage(role=role, content=text), category, group)


@pytest.mark.parametrize("profile", ["chat_v1", "rag_v1", "tool_v1"])
def test_bounded_shares(profile):
    for window in (1, 99, 32000, 128000, 10000000):
        caps = resolve_allocation(window, profile)
        assert sum(astuple(caps)) <= window
        assert min(astuple(caps)) >= 0
        assert caps.memory <= 4096
    assert sum(astuple(resolve_allocation(32000, profile))) == 32000
    assert (
        resolve_allocation(128000, profile).retrieval > resolve_allocation(32000, profile).retrieval
    )


def test_new_publication_preserves_custom_ceiling_and_legacy_shape():
    budget = dict(max_retrieval_tokens=5000, max_tool_result_tokens=4000)
    sources = dict(max_retrieval_tokens="CUSTOM", max_tool_result_tokens="DEFAULT")
    memory = {"long_term_memory": True}
    new_publish_budget(budget, sources, 32000, "legacy", memory)
    assert memory["max_memory_tokens"] == 2560
    assert budget == dict(max_retrieval_tokens=5000, max_tool_result_tokens=4000)
    memory.update(max_memory_tokens_source="CUSTOM", max_memory_tokens=12)
    new_publish_budget(budget, sources, 32000, "tool_v1", memory)
    assert ContextBudgetConfig(**budget).allocation_profile == "legacy"
    assert budget["max_retrieval_tokens"] == 5000
    assert budget["max_tool_result_tokens"] == 11200
    assert memory["max_memory_tokens"] == 12
    with pytest.raises(ValueError):
        ContextBudgetConfig(allocation_profile="tool_v2")


def test_intersection_mandatory_suffix_and_atomic_working_state():
    p = policy()
    messages = [
        msg(C.CURRENT_USER_TASK, "u" * 2000),
        msg(C.CONVERSATION, "a" * 500),
        msg(C.CONVERSATION, "b" * 1400),
        msg(C.WORKING_STATE, "w" * 501),
    ]
    result = p.admit(messages)
    assert result.usage.available_input == 10000
    assert result.message_categories == (C.CURRENT_USER_TASK, C.CONVERSATION)
    assert result.usage.truncated_by_category[C.CONVERSATION] == 500
    assert result.usage.truncated_by_category[C.WORKING_STATE] == 501
    assert p.admit([msg(C.WORKING_STATE, "w" * 500)]).usage.estimated_input_after == 500
    for category, n in ((C.CURRENT_USER_TASK, 2001), (C.CONVERSATION, 1801)):
        with pytest.raises(AgentHubError):
            p.admit([msg(category, "x" * n)])
        assert policy("legacy").admit([msg(category, "x" * n)]).usage.estimated_input_after == n


def test_projected_pools_and_group_accounting():
    memory = msg(
        C.MEMORY,
        json.dumps(
            {
                "memories": [
                    {"id": str(uuid4()), "kind": "FACT", "content": "x" * 200} for _ in range(5)
                ]
            }
        ),
    )
    rag = msg(C.RAG_EVIDENCE, json.dumps({"text": "r" * 7000}), "turn")
    tool = msg(C.TOOL_RESULT, json.dumps({"text": "t" * 7000}), "turn")
    dialogue = msg(C.CONVERSATION, "a" * 1800, "turn")
    usage = policy().admit([memory, dialogue, rag, tool]).usage
    retained = usage.retained_by_category
    assert 0 < retained[C.MEMORY] <= 500
    assert 4000 < retained[C.RAG_EVIDENCE] <= 4200
    assert 900 < retained[C.TOOL_RESULT] <= 1000
    assert retained[C.CONVERSATION] == 1800
    assert (
        policy().admit([rag]).usage.retained_by_category[C.RAG_EVIDENCE] == retained[C.RAG_EVIDENCE]
    )
    assert policy(max_memory_tokens=0).admit([memory]).messages == ()
    legacy = policy("legacy").admit([memory, rag]).usage.retained_by_category
    assert legacy[C.MEMORY] + legacy[C.RAG_EVIDENCE] <= 5000


def test_report_from_actual_usage_does_not_infer_loss_from_retained_or_leak_content():
    p = policy()
    clipped = p.admit([msg(C.WORKING_STATE, "private" * 100)]).usage
    normal = p.admit([msg(C.CURRENT_USER_TASK, "ok")]).usage
    rows = [json.dumps(allocation_telemetry(u)) for u in (clipped, normal)]
    assert "private" not in rows[0]
    report = calibration_report([*rows, "{}", "bad"], minimum=2)
    assert report["rejected_rows"] == 2
    (group,) = report["groups"]
    assert group["mean_window_utilization"] == normal.window_utilization / 2
    assert group["truncation_rate"] == 0.5
    assert group["truncated_tokens_by_category"]["WORKING_STATE"] == 700
    assert group["above_target"] == ["WORKING_STATE"]
    assert group["review"] == "review_pool_balance_and_atomic_groups"
    assert calibration_report(rows)["groups"][0]["review"] == "insufficient_sample"
