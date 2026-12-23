"""Native SSE timing must follow the actual message deltas."""

import json
from unittest.mock import Mock

import httpx
import pytest

from packages.model_gateway import timing
from packages.model_gateway.adapters.openai_compatible.streaming import stream_response
from packages.model_gateway.contracts import ModelStreamEventType
from packages.model_gateway.errors import ModelGatewayError, ModelGatewayErrorCode

pytestmark = pytest.mark.asyncio


def _stream(*deltas, finish="stop"):
    choices = [{"delta": delta} for delta in deltas]
    if finish:
        choices.append({"delta": {}, "finish_reason": finish})
    wire = "".join("data: " + json.dumps({"choices": [choice]}) + "\n\n" for choice in choices)
    return stream_response(httpx.Response(200, content=wire), Mock(model="m"), Mock(provider="p"))


async def test_invisible_prefix_preserved_but_only_first_visible_delta_marks(monkeypatch):
    marks = []
    monkeypatch.setattr(timing, "mark", marks.append)
    prefix = [" \t\n", "\u200b\ufeff\u200d", "\u0301\u2800"]
    stream = _stream(
        {"reasoning_content": "thinking"},
        *({"content": part} for part in prefix),
        {"content": "。"},
        {"content": "next"},
    )
    for part in prefix:
        assert (await anext(stream)).message_delta == part
        assert marks == ["first_reasoning_ms"]
    assert (await anext(stream)).message_delta == "。"
    assert marks == ["first_reasoning_ms", "first_content_ms"]
    assert (await anext(stream)).message_delta == "next"
    completed = await anext(stream)
    assert completed.event_type == ModelStreamEventType.COMPLETED
    assert completed.response.content == "".join(prefix) + "。next"
    assert completed.response.finish_reason == "stop"
    assert await anext(stream, None) is None
    assert marks == ["first_reasoning_ms", "first_content_ms"]


@pytest.mark.parametrize(("field", "finish"), [("content", "length"), ("refusal", "refusal")])
async def test_visible_first_packet(field, finish):
    attempt = timing.GatewayTiming(Mock(), started=0, operation="stream")
    stream = _stream({field: "答"}, finish=finish)
    with attempt.bind():
        assert (await anext(stream)).message_delta == "答"
        assert "first_content_ms" in attempt.values
        assert (await anext(stream)).response.finish_reason == finish
        assert await anext(stream, None) is None


async def test_only_emitted_text_counts():
    attempt = timing.GatewayTiming(Mock(), started=0, operation="stream")
    with attempt.bind():
        events = [event async for event in _stream({"content": " ", "refusal": "unused"})]
    assert events[-1].response.content == " "
    assert "first_content_ms" not in attempt.values


@pytest.mark.parametrize(
    "delta",
    [{"content": ["bad"]}, {"refusal": 1}, {"content": "x", "tool_calls": [False]}],
)
async def test_malformed_delta_never_marks(delta):
    attempt = timing.GatewayTiming(Mock(), started=0, operation="stream")
    with attempt.bind(), pytest.raises(ModelGatewayError) as exc:
        await anext(_stream(delta))
    assert exc.value.code == ModelGatewayErrorCode.MODEL_BAD_RESPONSE
    assert "first_content_ms" not in attempt.values
