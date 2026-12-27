"""Synthetic differential checks against the native and voice serializers."""

import asyncio
import json
from dataclasses import replace
from unittest.mock import Mock

import httpx
import pytest

from packages.evaluation.intent_service import _classify_request
from packages.model_gateway.contracts import ResolvedModelExecutionPlan
from packages.model_gateway.models import ProviderCredential
from packages.model_gateway.night_policy import checked_profile
from packages.voice.contracts import Usage, VoiceError
from packages.voice.provider import AliyunVoiceProvider
from scripts.night_dispatch import (
    BASE,
    _answer,
    build_request,
    diagnostics,
    native,
    profile,
    run_one,
)


def test_native_intent_is_classification_only():
    text = "请严格证明。只检查是否发生未审批就执行的情况。"
    plan = ResolvedModelExecutionPlan(profile("intent"))
    credential = ProviderCredential(provider="openai-compatible", base_url=BASE)
    expected = native(plan.primary, credential, _classify_request(plan, text), stream=False)
    assert expected == build_request("intent", text, "B") == build_request("intent", text, "C")
    assert expected["max_tokens"] == 64 and expected["enable_thinking"] is False
    assert expected["messages"][-1]["content"] == text and "tools" not in expected


@pytest.mark.parametrize(("expr", "gold"), [("计算 (15+4)×6", "114"), ("请计算 42÷7+11", "17")])
def test_checked_integer_fixed_body(expr, gold):
    b, low, c = [build_request("answer", expr, arm) for arm in ("B", "low", "C")]
    assert gold in b["messages"][-1]["content"]
    assert b.pop("reasoning_effort") == "high"
    assert low.pop("reasoning_effort") == "low"
    assert b == low == dict(c, enable_thinking=True)
    assert c["enable_thinking"] is False


@pytest.mark.parametrize(
    "text",
    [
        "计算 (15+4)×6，并解释为什么",
        "计算 (12+3)÷0",
        "计算 (12+3)÷7",
        "计算 (12+3)÷7，核对资料：算式结果为 2。",
        "请严格证明两个奇数之和为偶数。",
        "介绍一下 HTTP 304。",
    ],
)
def test_abstention(text):
    assert build_request("answer", text, "B") == build_request("answer", text, "C")


def test_no_rewrite_of_fixed_or_protected_request():
    p = profile("answer")
    req = _answer(ResolvedModelExecutionPlan(p), "计算 (15+4)×6")
    fixed = replace(p, capabilities=replace(p.capabilities, reasoning_mode="high"))
    assert checked_profile(fixed, req, checked_integer=True) is fixed
    assert checked_profile(p, req, checked_integer=False) is p
    for change in (
        {"preserve_high_effort": True},
        {"user_task_span": None},
        {"intent_classification": True},
    ):
        assert checked_profile(p, replace(req, **change), checked_integer=True) is p


@pytest.mark.parametrize("text", ["什么是缓存？", "请严格证明两个奇数之和为偶数。"])
def test_voice_wire_matches_real_generate_without_transport(text):
    body = build_request("voice", text, "B")
    sent = []

    async def capture(request):
        sent.append(json.loads(request.content))
        return httpx.Response(503)

    async def check():
        provider = AliyunVoiceProvider("ws-dev.cn-beijing.maas.aliyuncs.com", "fixture")
        await provider.aclose()
        async with httpx.AsyncClient(transport=httpx.MockTransport(capture)) as client:
            provider._http = client
            events = provider.generate(
                body["messages"],
                purpose="reasoning" if body["enable_thinking"] else "expert",
                max_tokens=body["max_tokens"],
                usage=Usage(),
            )
            with pytest.raises(VoiceError):
                await anext(events)

    asyncio.run(check())
    assert sent == [body]


def test_voice_budget_then_thinking_ablation():
    already = "四台泵每台每秒排三升水，持续五秒共排多少升？"
    assert build_request("voice", already, "B") == build_request("voice", already, "C")
    text = "三台泵每台每分钟处理七件物料，两分钟共处理几件？"
    b, cap, c = [build_request("voice", text, a) for a in ("B", "cap", "C")]
    assert b["max_tokens"] == 240 and not b["enable_thinking"]
    assert cap == dict(b, max_tokens=2048)
    assert c == dict(cap, enable_thinking=True)
    for prefix in ["只要提示，", "例如，", "不用推导，"]:
        assert build_request("voice", prefix + text, "B") == build_request(
            "voice", prefix + text, "C"
        )


def test_no_implicit_retry_or_invalid_dispatch():
    cb = Mock(side_effect=TimeoutError)
    with pytest.raises(ValueError):
        run_one("wrong", "输入", "B", cb)
    with pytest.raises(ValueError):
        run_one("answer", "", "B", cb)
    with pytest.raises(TimeoutError):
        run_one("intent", "查已有报告", "B", cb)
    cb.assert_called_once()


def test_summary_contains_no_question_or_gold():
    result = diagnostics([("intent", "一个临时问题", "a-secret-label")])
    assert "临时问题" not in str(result) and "a-secret-label" not in str(result)
    assert result["synthetic"]["intent"]["changed"] == 0


@pytest.mark.parametrize("finish", ["length", "stop"])
def test_blind_projection(finish):
    from decimal import Decimal

    from scripts.night_dispatch import run_blind

    item = dict(opaque_id="q-a", repeat=1, step=1, input={"task": "intent", "text": "验收检索召回"})

    def fake(body):
        assert "q-a" not in str(body)
        return dict(
            model=body["model"],
            answer="RETRIEVAL",
            finish_reason=finish,
            total_ms=58,
            usage={
                "prompt_tokens": 100,
                "completion_tokens": 10,
                "completion_tokens_details": {"reasoning_tokens": 3},
            },
        )

    result = run_blind(item, "B", fake)
    assert result["opaque_id"] == "q-a" and "arm" not in result
    assert result["status"] == ("complete" if finish == "stop" else "incomplete")
    assert Decimal(result["estimated_cny"]) == Decimal("0.00028")
    assert result["usage"]["cached_tokens"] is None
    assert result["first_content_ms"] is None and result["total_ms"] == 58
    item["input"]["gold"] = "forbidden"
    with pytest.raises(ValueError):
        run_blind(item, "C", fake)
