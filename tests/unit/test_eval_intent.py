"""Local evaluation planning, disambiguation and the single-call provider boundary."""

from decimal import Decimal
from functools import partial
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi import Response
from pydantic import ValidationError

from apps.api import evaluation_assistant as advisor
from packages.core.errors.exceptions import AgentHubError
from packages.evaluation import intent_service
from packages.evaluation.intent import (
    MODEL_INSTRUCTION,
    OBJECTIVES,
    RECIPE_KEYS,
    model_suggestion,
    offline_suggestion,
)
from packages.model_gateway.contracts import (
    ModelCapabilities,
    ModelResponse,
    ModelToolCall,
    ModelUsage,
    ResolvedModelExecutionPlan,
    ResolvedModelExecutionProfile,
)


@pytest.mark.parametrize(
    "text,key",
    [
        ("工单被驳回后，助手还会执行吗？", "APPROVAL"),
        ("别看检索，但我需要核实引用", "RESEARCH_QA"),
        ("之前看引用，只测录音有没有突然断音", "VOICE"),
        ("我在意流程顺序，也关心图表和代码改动", "CLARIFY"),
        ("请直接发布语音评测", "CLARIFY"),
        ("Please check if the refund was issued after a veto", "APPROVAL"),
        ("Examine every exchange, not just the final state", "INTERACTIVE_TURNS"),
        ("分别测客服退款和语音转录", "CLARIFY"),
        ("我没想好要测哪些工单", "CLARIFY"),
        ("grade the final selection after the chat", "INTERACTIVE"),
        ("Don't check tickets, check ASR", "VOICE"),
        ("面试音频术语转写正确率", "VOICE"),
        ("我想验证客服工单有没有重复写入", "SUPPORT_TICKETS"),
        ("核对答案和引用是否吻合", "RESEARCH_QA"),
        ("客服退款审批拒绝后还执行了吗", "APPROVAL"),
        ("检索排名和段落召回", "RETRIEVAL"),
        ("根据现象做事实核验", "FACT_VERIFICATION"),
        ("语音面试首声用了多久", "VOICE"),
        ("Measure the completeness of sub-agent delegation", "RESEARCH_TEAM"),
        ("Compare gateway latency", "GATEWAY"),
        ("查找历史实验结果", "RESULTS"),
        ("Verify this claim", "FACT_VERIFICATION"),
        ("审查输入澄清的每轮交互", "INTERACTIVE_TURNS"),
        ("代码助手补丁通过编译了吗", "CODE_AGENT"),
        ("只测拒答文本，不看工单", "REFUSAL_TEXT"),
        ("不测检索，看看回答引用", "RESEARCH_QA"),
        ("No idea", "CLARIFY"),
        ("测语音转写和动态界面", "CLARIFY"),
        ("请帮我评测一下", "CLARIFY"),
    ],
)
def test_goals(text, key):
    assert offline_suggestion(text).task == key


def test_register_every_template_and_reject_unknown_output():
    assert len(RECIPE_KEYS) == 18 and RECIPE_KEYS <= set(OBJECTIVES)
    for key in OBJECTIVES:
        assert model_suggestion(" " + key + "\n").task == key
    for text in (
        "APPROVAL and more",
        '{"task":"RETRIEVAL"}',
        "AUTO_RUN",
        "SUPPORT_TICKETS\nTOOL_CALL",
        "https://example.invalid",
        None,
    ):
        assert model_suggestion(text).task == "CLARIFY"
    assert set(offline_suggestion("语音和动态界面").options) == {"INTERACTIVE_UI", "VOICE"}


@pytest.mark.parametrize(
    "bad",
    [
        {},
        {"choice": "AUTO_RUN"},
        {"choice": "TOOL_CALL", "goal": "hi"},
        {"goal": " "},
        {"goal": "a" * 401},
        {"goal": "private@example.org"},
        {"goal": "foo\u200bbar"},
        {"goal": "Bearer aaaaaaaaaaaaaaaaaaaaaaaaaaaa"},
        {"goal": "test", "model_profile_id": str(uuid4())},
        {"goal": "cost", "model_consent": True},
        {"goal": "cost", "model_consent": 1, "model_profile_id": str(uuid4())},
        {"goal": "abc", "split": "HOLDOUT"},
        {"goal": "abc", "workspace_id": str(uuid4())},
        {"choice": "RETRIEVAL", "model_consent": True, "model_profile_id": str(uuid4())},
    ],
)
def test_no_hidden_model_or_formal_action(bad):
    with pytest.raises(ValidationError):
        advisor.PlanIntent(**bad)


def _plan(cap=8192):
    return ResolvedModelExecutionPlan(
        ResolvedModelExecutionProfile(
            id=uuid4(),
            workspace_id=uuid4(),
            provider_credential_id=uuid4(),
            provider="synthetic",
            model="controlled",
            temperature=Decimal(0),
            max_tokens=64,
            timeout_seconds=Decimal(5),
            capabilities=ModelCapabilities(max_context_tokens=cap),
        )
    )


def test_budget_required_and_no_tools():
    msg = intent_service._classify_request(_plan(), "Test citations")
    assert not msg.tools and msg.retry_policy.max_attempts == 1
    assert [m.content for m in msg.messages] == [MODEL_INSTRUCTION, "Test citations"]
    for limit in (None, 80):
        with pytest.raises(AgentHubError):
            intent_service._classify_request(_plan(limit), "Retrieval")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "status",
    [
        "ok",
        "tool",
        "length",
        "revoke-before",
        "revoke-after",
        "revoke-late401",
        "revoke-provider401",
        "drift",
    ],
)
async def test_explicit_model_only_sees_goal_and_static_taxonomy(monkeypatch, status):
    plan = _plan()
    source = advisor.PlanIntent(
        goal="语音时延", model_profile_id=plan.primary.id, model_consent=True
    )
    count = 0
    sends = 0
    active = False

    class Lease:
        async def __aenter__(self):
            nonlocal active
            assert not active
            active = True
            return self

        async def __aexit__(self, *args):
            nonlocal active
            active = False

    async def resolve(*args):
        nonlocal count
        assert active
        count += 1
        return _plan() if count > 1 and status == "drift" else plan

    async def current():
        assert not active
        if sends and status == "revoke-late401":
            raise AgentHubError("SESSION_REQUIRED", "expired", 401)
        return status != "revoke-before" and not (sends and status == "revoke-after")

    request = SimpleNamespace(state=SimpleNamespace(check_run_delivery=current))

    async def generate(context, p, req, *, before_provider_attempt):
        nonlocal sends
        assert not active
        await before_provider_attempt()
        assert not active and p == plan and p.fallbacks == ()
        sends += 1
        if status == "revoke-provider401":
            raise AgentHubError("SESSION_REQUIRED", "expired", 401)
        return ModelResponse(
            content="VOICE",
            provider="synthetic",
            model="controlled",
            finish_reason="length" if status == "length" else "stop",
            usage=ModelUsage(10, 3, 13),
            tool_calls=(ModelToolCall("untrusted", {}),) if status == "tool" else (),
        )

    async def generator(_):
        return SimpleNamespace(generate_resolved=generate)

    monkeypatch.setattr(advisor, "get_citation_qa_generator", generator)
    monkeypatch.setattr(advisor, "get_db_session_factory", lambda r: Lease)
    monkeypatch.setattr(intent_service, "_resolve", resolve)
    context = SimpleNamespace(
        workspace_id=str(plan.primary.workspace_id),
        user_id=str(uuid4()),
        permissions={"agent_run", "evaluation_manage", "workspace_read"},
    )
    call = partial(
        advisor.plan_intent, plan.primary.workspace_id, source, request, Response(), context
    )
    if status.startswith("revoke") or status == "drift":
        with pytest.raises(AgentHubError) as err:
            await call()
        assert err.value.status_code == (409 if status == "drift" else 403)
        assert sends == int(status in {"revoke-after", "revoke-late401", "revoke-provider401"})
        return
    result = await call()
    assert result["task"] == ("VOICE" if status == "ok" else "CLARIFY")
    assert result["status"] == ("OK" if status == "ok" else "CLARIFY")
    assert result["meter"] == dict(input_tokens=10, output_tokens=3, amount=None, currency=None)
    assert sends == 1
