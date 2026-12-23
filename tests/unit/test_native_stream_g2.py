"""Offline wire tests for the native adapter. No credentials, DNS or live provider."""

import asyncio
import json

import httpx
import pytest

from packages.model_gateway import timing
from packages.model_gateway.adapters.openai_compatible import adapter, streaming
from packages.model_gateway.contracts import ModelMessage, ModelRequest, ModelUsage
from packages.model_gateway.egress import ProviderEgressPolicy
from packages.model_gateway.errors import ModelGatewayError, ModelGatewayErrorCode
from packages.model_gateway.models import ModelProfile, ProviderCredential

pytestmark = pytest.mark.asyncio
DONE = b"data: [DONE]\n\n"
USAGE = {"prompt_tokens": 3, "completion_tokens": 2, "total_tokens": 5}


class Wire(httpx.AsyncByteStream):
    def __init__(self, *blocks):
        self.blocks = blocks
        self.closed = False
        self.waiting = asyncio.Event()

    async def __aiter__(self):
        for block in self.blocks:
            if block is None:
                self.waiting.set()
                await asyncio.Future()
            elif isinstance(block, Exception):
                raise block
            else:
                yield block

    async def aclose(self):
        self.closed = True


def setup_wire(wire, status=200):
    sent = []

    def respond(request):
        sent.append(request)
        return httpx.Response(status, stream=wire, headers={"retry-after": "4"})

    native = adapter.NativeProviderAdapter(
        egress_policy=ProviderEgressPolicy(),
        egress_transport_factory=lambda *_: httpx.MockTransport(respond),
    )
    profile = ModelProfile(model="demo", temperature=0, max_tokens=32, timeout_seconds=1)
    credential = ProviderCredential(
        provider="openai-compatible", secret="synthetic", base_url="https://g2.invalid/v1/"
    )
    request = ModelRequest(messages=(ModelMessage(role="user", content="ping"),))
    return native, (profile, credential, request), sent


def event(**raw):
    return b"data: " + json.dumps(raw, ensure_ascii=False).encode() + b"\n\n"


def delta(**values):
    return event(choices=[{"delta": values}])


async def collect(*blocks):
    wire = Wire(*blocks)
    native, args, sent = setup_wire(wire)
    try:
        return [item async for item in native.stream(*args)]
    finally:
        assert len(sent) == 1 and wire.closed


async def test_split_utf8_crlf_multiline_and_private_reasoning(monkeypatch):
    marks = []
    monkeypatch.setattr(timing, "mark", marks.append)
    body = (
        b"\xef\xbb\xbf: hello\r\n\r\n"
        + delta(reasoning_content="internal")
        + 'data: {"choices":\r\ndata: [{"delta":{"content":"汉[DONE]字"}}]}\r\n\r\n'.encode()
        + delta(refusal="拒绝")
        + event(choices=[], usage=USAGE)
        + b"data: [DONE]\r\r"
    )
    items = await collect(*(bytes([b]) for b in body), None)
    assert "internal" not in repr(items)
    assert marks == ["first_reasoning_ms", "first_content_ms"]
    assert items[-2].usage == ModelUsage(3, 2, 5)
    assert items[-1].response.content == "汉[DONE]字拒绝"


@pytest.mark.parametrize(
    "terminal",
    [DONE, event(choices=[{"finish_reason": "stop"}]), event(choices=[], usage=USAGE)],
)
async def test_real_completion_evidence_only(terminal):
    result = (await collect(delta(content="x"), terminal))[-1].response
    assert result.content == "x"
    if terminal != event(choices=[], usage=USAGE):
        assert result.usage is result.cost_estimate is None


@pytest.mark.parametrize(
    "body",
    [
        delta(content="[DONE]"),
        delta(content="abc") + b"data: [DONE]\n",
        event(choices=[{"delta": {"content": "abc"}}], usage=USAGE),
        delta(content="a") + event(choices=[], usage=USAGE) + delta(content="b"),
        delta(content="abc") + event(choices=[], usage={"prompt_tokens": 1}),
        DONE,
    ],
)
async def test_eof_without_evidence(body):
    with pytest.raises(ModelGatewayError) as exc:
        await collect(body)
    assert exc.value.code == ModelGatewayErrorCode.MODEL_STREAM_INTERRUPTED


@pytest.mark.parametrize(
    "body",
    [
        b"data: \xff\n\n",
        b'data: {"choices":[],"choices":[]}\n\n',
        event(error={"message": "internal"}),
        b"event: error\ndata: {}\n\n",
        delta(content=["internal"]),
        delta(tool_calls=[{"index": True}]),
        delta(tool_calls=[{"function": {"name": "f", "arguments": '{"x":2,"x":3}'}}]),
        delta(tool_calls=[{"id": "a"}]) + delta(tool_calls=[{"id": "b"}]),
    ],
)
async def test_bad_frame_no_completion(body):
    with pytest.raises(ModelGatewayError) as exc:
        await collect(body, DONE)
    assert exc.value.code == ModelGatewayErrorCode.MODEL_BAD_RESPONSE
    assert "internal" not in str(exc.value)


async def test_interleaved_tools_ordered_by_index():
    items = await collect(
        delta(tool_calls=[{"index": 1, "function": {"name": "b", "arguments": '{"x":'}}]),
        delta(tool_calls=[{"index": 0, "function": {"name": "a", "arguments": "{}"}}]),
        delta(tool_calls=[{"index": 1, "function": {"arguments": "2}"}}]),
        DONE,
    )
    assert [item.tool_call_delta.index for item in items[:-1]] == [1, 0, 1]
    calls = items[-1].response.tool_calls
    assert [call.name for call in calls] == ["a", "b"]
    assert calls[1].arguments == {"x": 2}


async def test_release_before_publishing_trailer():
    wire = Wire(delta(content="x"), event(choices=[], usage=USAGE), DONE, None)
    native, args, sent = setup_wire(wire)
    stream = native.stream(*args)
    assert (await anext(stream)).message_delta == "x"
    assert (await anext(stream)).usage == ModelUsage(3, 2, 5)
    assert wire.closed and len(sent) == 1
    await stream.aclose()


async def test_earlier_usage_trailer_does_not_price_a_later_delta():
    items = await collect(
        delta(content="x"), event(choices=[], usage=USAGE), delta(content="y"), DONE
    )
    assert items[-1].response.content == "xy"
    assert items[-1].response.usage is None and items[-1].response.cost_estimate is None


async def test_wire_failure_after_visible_delta_never_retries():
    wire = Wire(delta(content="x"), httpx.ReadError("private detail"))
    native, args, sent = setup_wire(wire)
    stream = native.stream(*args)
    assert (await anext(stream)).message_delta == "x"
    with pytest.raises(ModelGatewayError) as exc:
        await anext(stream)
    assert "private detail" not in str(exc.value)
    assert wire.closed and len(sent) == 1


async def test_health_single_nonstream_request():
    wire = Wire(b'{"choices":[{"message":{"content":"ok"}}]}')
    native, args, sent = setup_wire(wire)
    await native.health(*args[:2])
    assert wire.closed and len(sent) == 1
    assert json.loads(sent[0].content)["stream"] is False


@pytest.mark.parametrize("cancel", [True, False])
async def test_early_exit_closes_response(cancel):
    wire = Wire(delta(content="x"), None)
    native, args, sent = setup_wire(wire)
    stream = native.stream(*args)
    assert (await anext(stream)).message_delta == "x"
    if cancel:
        task = asyncio.create_task(anext(stream))
        await asyncio.wait_for(wire.waiting.wait(), timeout=1)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    else:
        await stream.aclose()
    assert wire.closed and len(sent) == 1


async def test_complete_refusal_and_request_shape():
    wire = Wire(b'{"choices":[{"message":{"refusal":"no","reasoning_content":"internal"}}]}')
    native, args, sent = setup_wire(wire)
    result = await native.complete(*args)
    assert wire.closed and len(sent) == 1
    assert result.content == "no" and result.usage is None and "internal" not in repr(result)
    assert str(sent[0].url) == "https://g2.invalid/v1/chat/completions"
    assert sent[0].headers["authorization"] == "Bearer synthetic"
    assert "synthetic" not in sent[0].content.decode()


@pytest.mark.parametrize("status", [400, 429])
async def test_http_failure_bounded_and_never_retried(status):
    wire = Wire(
        b'{"error":{"code":"context_length_exceeded"}}'
        if status == 400
        else b"x" * (adapter.MAX_ERROR_BYTES + 1)
    )
    native, args, sent = setup_wire(wire, status)
    with pytest.raises(ModelGatewayError) as exc:
        await native.complete(*args)
    assert wire.closed and len(sent) == 1
    if status == 400:
        assert exc.value.code == ModelGatewayErrorCode.MODEL_CONTEXT_LENGTH_EXCEEDED
    else:
        assert exc.value.code == ModelGatewayErrorCode.MODEL_RATE_LIMITED
        assert exc.value.retry_after_seconds == 4


async def test_wire_limits(monkeypatch):
    monkeypatch.setattr(adapter, "MAX_RESPONSE_BYTES", 12)
    wire = Wire(b"12345678", b"12345678", None)
    native, args, sent = setup_wire(wire)
    with pytest.raises(ModelGatewayError):
        await native.complete(*args)
    assert wire.closed and len(sent) == 1
    monkeypatch.setattr(streaming, "MAX_EVENT_BYTES", 16)
    with pytest.raises(ModelGatewayError):
        await collect(b"data: ", b"x" * 12, None)
    monkeypatch.setattr(streaming, "MAX_STREAM_BYTES", 24)
    with pytest.raises(ModelGatewayError):
        await collect(b": ping\n\n" * 4, None)
