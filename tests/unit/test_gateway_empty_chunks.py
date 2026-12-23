"""Exercise the gateway's visibility boundary with native SSE and no network."""

import json
from decimal import Decimal

import httpx
import pytest

from packages.model_gateway.adapters.openai_compatible.adapter import NativeProviderAdapter
from packages.model_gateway.contracts import ModelStreamEventType as Event
from packages.model_gateway.contracts import ModelUsage, has_visible_content
from packages.model_gateway.egress import ProviderEgressPolicy
from packages.model_gateway.errors import (
    EmptyModelResponseError,
    ModelGatewayError,
    ModelGatewayErrorCode,
)
from packages.model_gateway.gateway import ModelGatewayService, capture_rejected_model_responses
from tests.unit.test_model_gateway_service import FakeRepository, request, setup_chain
from tests.unit.test_native_stream_g2 import DONE, USAGE, Wire, delta, event

pytestmark = pytest.mark.asyncio
TRAILER = event(choices=[], usage={**USAGE, "prompt_cache_hit_tokens": 0})
PRIVATE = "private-reasoning-never-publish"


def stream(*blocks, fallback=True):
    context, profiles, credential = setup_chain()
    profiles[0].model = "deepseek-flash"
    if not fallback:
        profiles[0].fallback_profile_id = None
    sent = []

    def respond(req):
        model = json.loads(req.content)["model"]
        sent.append(model)
        wire = Wire(delta(content="backup"), DONE) if model == "fallback" else Wire(*blocks)
        return httpx.Response(200, stream=wire)

    adapter = NativeProviderAdapter(
        egress_policy=ProviderEgressPolicy(),
        egress_transport_factory=lambda *_: httpx.MockTransport(respond),
    )
    gateway = ModelGatewayService(FakeRepository(profiles, [credential]), adapter)
    return gateway.stream(context, profiles[0].id, request(retry_attempts=2)), sent


@pytest.mark.parametrize(
    "chunk",
    [
        delta(reasoning_content=PRIVATE),
        delta(content=" \t\n"),
        delta(content="\u200b\ufeff\u2060"),
        delta(content="\u0301\ufe0f\u2800\u3164"),
    ],
)
@pytest.mark.parametrize("fallback", [False, True])
async def test_empty_attempt_is_invisible_but_billed(chunk, fallback):
    events, sent = stream(
        chunk, event(choices=[{"finish_reason": "length"}]), TRAILER, fallback=fallback
    )
    seen = []
    with capture_rejected_model_responses() as rejected:
        if fallback:
            seen = [item async for item in events]
            assert [item.event_type for item in seen] == [Event.MESSAGE_DELTA, Event.COMPLETED]
            assert seen[0].message_delta == seen[1].response.content == "backup"
            assert seen[1].response.usage is None
        else:
            with pytest.raises(EmptyModelResponseError) as caught:
                async for item in events:
                    seen.append(item)
            assert not seen and caught.value.output_limit_reached
    assert sent == ["deepseek-flash"] + (["fallback"] if fallback else [])
    (receipt,) = rejected
    assert receipt.content == "" and receipt.usage == ModelUsage(3, 2, 5, 0)
    assert receipt.cost_estimate.amount == Decimal("0.000022")
    assert PRIVATE not in repr((seen, rejected))


async def test_mixed_fragments_preserve_format_and_usage_only_trailer():
    parts = ["  ", "甲", "\n", "乙", " "]
    events, sent = stream(
        delta(reasoning_content=PRIVATE),
        delta(content=""),
        *(delta(content=part) for part in parts),
        TRAILER,
    )
    seen = [item async for item in events]
    assert [item.message_delta for item in seen[:-2]] == parts
    assert seen[-2].event_type == Event.USAGE and seen[-1].event_type == Event.COMPLETED
    assert seen[-1].response.content == "".join(parts)
    assert seen[-1].response.usage == seen[-2].usage == ModelUsage(3, 2, 5, 0)
    assert sent == ["deepseek-flash"] and PRIVATE not in repr(seen)


@pytest.mark.parametrize(
    "tail", [(), (httpx.ReadError(PRIVATE),), (event(error={"message": PRIVATE}),)]
)
async def test_visible_output_cannot_retry_or_complete_on_interruption(tail):
    events, sent = stream(delta(reasoning_content=PRIVATE), delta(content="partial"), *tail)
    seen = []
    with pytest.raises(ModelGatewayError) as caught:
        async for item in events:
            seen.append(item)
    assert caught.value.code == ModelGatewayErrorCode.MODEL_STREAM_INTERRUPTED
    assert [item.message_delta for item in seen] == ["partial"]
    assert sent == ["deepseek-flash"] and PRIVATE not in repr((caught.value, seen))


async def test_usage_without_any_choice_is_not_a_completed_generation():
    events, sent = stream(TRAILER, DONE, fallback=False)
    seen = []
    with capture_rejected_model_responses() as rejected, pytest.raises(ModelGatewayError) as caught:
        async for item in events:
            seen.append(item)
    assert caught.value.code == ModelGatewayErrorCode.MODEL_STREAM_INTERRUPTED
    assert not seen and not rejected and sent == ["deepseek-flash"]


async def test_blank_filter_refusal_never_routes_around_provider():
    events, sent = stream(
        delta(content=" "), event(choices=[{"finish_reason": "content_filter"}]), TRAILER
    )
    seen = [item async for item in events]
    assert [item.event_type for item in seen] == [Event.USAGE, Event.COMPLETED]
    assert seen[-1].response.finish_reason == "content_filter"
    assert seen[-1].response.usage == ModelUsage(3, 2, 5, 0)
    assert sent == ["deepseek-flash"]


async def test_tool_delta_also_closes_the_fallback_window():
    tool = {"index": 0, "function": {"name": "lookup", "arguments": "{}"}}
    events, sent = stream(
        delta(reasoning_content=PRIVATE), delta(tool_calls=[tool]), httpx.ReadError(PRIVATE)
    )
    seen = []
    with pytest.raises(ModelGatewayError) as caught:
        async for item in events:
            seen.append(item)
    assert caught.value.code == ModelGatewayErrorCode.MODEL_STREAM_INTERRUPTED
    assert [item.tool_call_delta.name for item in seen] == ["lookup"]
    assert sent == ["deepseek-flash"] and PRIVATE not in repr(seen)


async def test_unicode_visibility_requires_a_base_character():
    for value in (
        "",
        " \t\r\n\u00a0\u2028",
        "\x00\x1f\x7f",
        "\u200b\u200c\u200d\u2060\ufeff",
        "\u0301\u0903\u20dd",
        "\ufe0f\U000e0100",
        "\u115f\u1160\u3164\uffa0\u2800",
    ):
        assert not has_visible_content(value)
    for value in ("。", "!", "0", "中文", "한", "e\u0301", "👩\u200d💻", "❤️", "\u2801"):
        assert has_visible_content(value)
        assert has_visible_content("\u200b" + value + "\ufeff")


async def test_split_emoji_and_combining_text_are_unchanged():
    parts = ["\t", "👩", "\u200d", "💻", "e", "\u0301", "！"]
    events, sent = stream(*(delta(content=part) for part in parts), DONE)
    seen = [item async for item in events]
    assert [item.message_delta for item in seen[:-1]] == parts
    assert seen[-1].response.content == "".join(parts)
    assert sent == ["deepseek-flash"]


async def test_oversized_invisible_attempt_reaches_receipt_before_fallback():
    events, sent = stream(*(delta(content="\u200b" * 512) for _ in range(12)), TRAILER)
    with capture_rejected_model_responses() as rejected:
        seen = [item async for item in events]
    assert [item.message_delta for item in seen] == ["backup", None]
    assert sent == ["deepseek-flash", "fallback"]
    (receipt,) = rejected
    assert receipt.usage == ModelUsage(3, 2, 5, 0)
    assert receipt.cost_estimate.amount == Decimal("0.000022")


async def test_invisible_prefix_is_bounded_without_losing_visible_text():
    prefix = "\u200b" * 4096
    events, sent = stream(delta(content=prefix), delta(content="\ufeff"), delta(content="。"), DONE)
    seen = [item async for item in events]
    assert [item.message_delta for item in seen[:-1]] == [prefix, "。"]
    assert seen[-1].response.content == prefix + "\ufeff。"
    assert sent == ["deepseek-flash"]
