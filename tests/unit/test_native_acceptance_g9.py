"""Native black-box checks. Only DNS and the socket peer are synthetic."""

import asyncio
import json
import socket
import traceback
from decimal import Decimal
from uuid import uuid4

import httpcore
import pytest
import pytest_asyncio
from httpcore._backends.mock import AsyncMockStream

from packages.model_gateway.contracts import (
    ModelMessage,
    ModelRequest,
    ModelToolCall,
    ModelToolDefinition,
    ModelUsage,
)
from packages.model_gateway.contracts import (
    ModelStreamEventType as Event,
)
from packages.model_gateway.egress import ProviderEgressPolicy
from packages.model_gateway.errors import ModelGatewayError
from packages.model_gateway.errors import ModelGatewayErrorCode as Code
from packages.model_gateway.models import ModelProfile, ProviderCredential

pytestmark = pytest.mark.asyncio
_SYNTHETIC_SECRET = "synthetic-g9-token"
MODEL = "g9-synthetic"
PROMPT = "g9-private-prompt"
DETAIL = "g9-private-provider-body"
REQUEST = ModelRequest(
    (ModelMessage("user", PROMPT),),
    tools=(ModelToolDefinition("lookup", {"type": "object"}),),
)
USAGE = {"prompt_tokens": 9, "completion_tokens": 2, "total_tokens": 11}


@pytest_asyncio.fixture(autouse=True)
async def _offline(monkeypatch):
    attempts = []

    def reject(*args, **kwargs):
        attempts.append(True)
        raise AssertionError("unexpected network access")

    with monkeypatch.context() as patch:
        patch.setattr(socket, "getaddrinfo", reject)
        patch.setattr(socket.socket, "connect", reject)
        patch.setattr(socket.socket, "connect_ex", reject)
        yield
    assert not attempts


def _completion_body(model, content="ok"):
    message = {"role": "assistant", "content": content}
    return json.dumps(
        {
            "id": "chatcmpl-synthetic",
            "model": model,
            "object": "chat.completion",
            "choices": [{"index": 0, "message": message, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 2, "completion_tokens": 1, "total_tokens": 3},
        }
    ).encode()


def _http_response(body, *, status=200, content_type="application/json", extra_headers=()):
    lines = [
        f"HTTP/1.1 {status} Synthetic",
        f"Content-Type: {content_type}",
        f"Content-Length: {len(body)}",
        "Connection: close",
        *(f"{k}: {v}" for k, v in extra_headers),
    ]
    return ("\r\n".join(lines) + "\r\n\r\n").encode() + body


class _Peer(AsyncMockStream):
    """Fragment the real HTTP response, optionally stalling before the final bytes."""

    def __init__(self, parts, address, stall):
        super().__init__([])
        self.address = address
        self.writes = []
        self.tls_calls = []
        self.parts = iter(parts)
        self.stall = stall
        self.waiting = asyncio.Event()
        self.closed = False

    def get_extra_info(self, info):
        if info == "server_addr":
            return self.address, 443
        return super().get_extra_info(info)

    async def start_tls(self, ssl_context, server_hostname=None, timeout=None):
        self.tls_calls.append((ssl_context, server_hostname))
        return self

    async def write(self, buffer, timeout=None):
        self.writes.append(bytes(buffer))

    async def read(self, max_bytes, timeout=None):
        part = next(self.parts, None)
        if part is not None:
            assert len(part) <= max_bytes
            return part
        if self.stall:
            self.waiting.set()
            await asyncio.Event().wait()
        return b""

    async def aclose(self):
        self.closed = True
        await super().aclose()


class _Wire(httpcore.AsyncNetworkBackend):
    def __init__(self, raw, *, peer="8.8.8.8", stall=False):
        self.response = raw
        self.peer_address = peer
        self.connect_calls = []
        self.streams = []
        self.stall = stall
        self.transports = []

    async def connect_tcp(self, host, port, **kwargs):
        self.connect_calls.append((host, port))
        # A single byte per read splits JSON, CRLF, UTF-8 and the SSE terminator.
        parts = (self.response[i : i + 1] for i in range(len(self.response)))
        stream = _Peer(parts, self.peer_address, self.stall)
        self.streams.append(stream)
        return stream

    def factory(self, endpoint, policy):
        from packages.model_gateway.adapters.common.transport import GuardedProviderTransport

        transport = GuardedProviderTransport(endpoint, policy, network_backend=self)
        self.transports.append(transport)
        return transport

    def call(self, *, provider="openai-compatible", address="8.8.8.8"):
        from packages.model_gateway.adapters.openai_compatible.adapter import NativeProviderAdapter

        async def resolve(host, port):
            assert (host, port) == ("g9.example", 443)
            return (address,)

        workspace = uuid4()
        credential = ProviderCredential(
            workspace_id=workspace,
            provider=provider,
            name="g9",
            secret=_SYNTHETIC_SECRET,
            base_url="https://g9.example/relay/v1",
        )
        profile = ModelProfile(
            workspace_id=workspace,
            provider_credential_id=credential.id,
            model=MODEL,
            temperature=Decimal("0"),
            max_tokens=32,
            timeout_seconds=Decimal("5"),
        )
        adapter = NativeProviderAdapter(
            egress_policy=ProviderEgressPolicy(resolver=resolve),
            egress_transport_factory=self.factory,
        )
        return adapter, (profile, credential, REQUEST)

    def sent(self):
        assert len(self.transports) == 1
        assert self.connect_calls == [("8.8.8.8", 443)]
        (peer,) = self.streams
        assert peer.closed
        assert peer.tls_calls[0][1] == "g9.example"
        raw = b"".join(peer.writes)
        assert raw.count(b"POST ") == 1
        headers, body = raw.split(b"\r\n\r\n", 1)
        assert headers.startswith(b"POST /relay/v1/chat/completions HTTP/1.1\r\n")
        assert b"authorization: bearer " + _SYNTHETIC_SECRET.encode() in headers.lower()
        assert _SYNTHETIC_SECRET.encode() not in body
        payload = json.loads(body)
        assert payload["model"] == MODEL
        assert payload["messages"] == [{"role": "user", "content": PROMPT}]
        assert payload["tools"][0]["function"]["name"] == "lookup"
        assert not {"api_key", "api_base", "client", "timeout", "num_retries"} & payload.keys()
        return payload


def _frame(delta, finish=None):
    return {"choices": [{"index": 0, "delta": delta, "finish_reason": finish}]}


def _sse(*frames, done=True, stall=False):
    data = ": heartbeat\r\n\r\n" + "".join(
        f"data: {json.dumps(frame, ensure_ascii=False)}\r\n\r\n" for frame in frames
    )
    raw = _http_response(
        (data + ("data: [DONE]\r\n\r\n" if done else "")).encode(),
        content_type="text/event-stream",
    )
    return _Wire(raw[: -len(b"data: [DONE]\r\n\r\n")] if stall else raw, stall=stall)


async def _consume(wire, stream, events):
    adapter, args = wire.call()
    if not stream:
        return await adapter.complete(*args)
    async for event in adapter.stream(*args):
        events.append(event)
    assert [e.event_type for e in events].count(Event.COMPLETED) == 1
    assert events[-1].event_type == Event.COMPLETED
    return events[-1].response


def _safe(error, caplog):
    rendered = "".join(traceback.format_exception(error)) + repr(vars(error)) + caplog.text
    for private in (_SYNTHETIC_SECRET, PROMPT, DETAIL):
        assert private not in rendered


@pytest.mark.parametrize("provider", ["deepseek", "openai", "openai-compatible"])
async def test_native_wire_complete(provider, monkeypatch):
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.invalid:3128")
    wire = _Wire(_http_response(_completion_body(MODEL, "合成")))
    adapter, args = wire.call(provider=provider)
    result = await adapter.complete(*args)
    assert result.content == "合成"
    assert result.provider_response_id == "chatcmpl-synthetic"
    assert result.usage == ModelUsage(2, 1, 3)
    assert not wire.sent().get("stream", False)


async def test_native_incremental_sse_with_literal_done_and_trailing_usage():
    wire = _sse(
        _frame({"role": "assistant"}),
        _frame({"content": "甲[DONE]"}),
        _frame({"content": "乙"}),
        _frame({}, "stop"),
        {"choices": [], "usage": USAGE},
    )
    events = []
    result = await _consume(wire, True, events)
    assert "".join(e.message_delta or "" for e in events) == result.content == "甲[DONE]乙"
    assert result.finish_reason == "stop"
    assert result.usage == ModelUsage(9, 2, 11)
    payload = wire.sent()
    assert payload["stream"] is True
    assert payload["stream_options"]["include_usage"] is True


def _tool(arguments, *, first=True):
    call = {"function": {"arguments": arguments}}
    if first:
        call.update(id="call_g9", type="function")
        call["function"]["name"] = "lookup"
    return call


@pytest.mark.parametrize("reason", ["content_filter", "refusal", "stop"])
@pytest.mark.parametrize("order", ["json", "same", "before", "after"])
async def test_native_rejection_blocks_tools(reason, order):
    refusal = {"refusal": "declined"} if reason == "stop" else {}
    calls = {"tool_calls": [_tool("{}")]}
    if order == "json":
        choice = {"message": {**calls, **refusal}, "finish_reason": reason}
        wire = _Wire(_http_response(json.dumps({"choices": [choice]}).encode()))
    elif order == "same":
        wire = _sse(_frame({**calls, **refusal}, reason))
    else:
        frames = [_frame(refusal, reason), _frame(calls)]
        if order == "after":
            frames.reverse()
        wire = _sse(*frames, _frame({}, "tool_calls"))
    events = []
    with pytest.raises(ModelGatewayError) as caught:
        await _consume(wire, order != "json", events)
    assert caught.value.code == Code.MODEL_BAD_RESPONSE
    assert not any(e.event_type in (Event.USAGE, Event.COMPLETED) for e in events)
    if order != "after":
        assert not any(e.event_type == Event.TOOL_CALL_DELTA for e in events)


@pytest.mark.parametrize(
    "later",
    [
        {"content": "b"},
        {"reasoning_content": "r"},
        {"refusal": "no"},
        {"tool_calls": [_tool("{}")]},
    ],
)
async def test_native_early_usage_cannot_price_later_output(later):
    finish = "tool_calls" if "tool_calls" in later else "stop"
    wire = _sse(
        {**_frame({"content": "a"}), "usage": USAGE},
        {**_frame(later), "usage": None},
        _frame({}, finish),
    )
    events = []
    result = await _consume(wire, True, events)
    assert result.usage is result.cost_estimate is None
    assert not any(e.event_type == Event.USAGE for e in events)


@pytest.mark.parametrize("trailer", [True, False])
async def test_native_updated_usage_survives_empty_stop(trailer):
    frames = [{**_frame({"content": "a"}), "usage": USAGE}, _frame({"content": "b"})]
    if trailer:
        frames.append({"choices": []})
    frames[-1]["usage"] = dict(USAGE, completion_tokens=3, total_tokens=12)
    events = []
    result = await _consume(_sse(*frames, _frame({"content": ""}, "stop")), True, events)
    assert result.content == "ab" and result.usage.total_tokens == 12
    assert [e.usage for e in events if e.event_type == Event.USAGE] == [result.usage]


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("valid", [True, False])
async def test_native_tool_arguments(stream, valid):
    tail = "7}" if valid else "7"
    if stream:
        wire = _sse(
            _frame({"tool_calls": [{"index": 0, **_tool('{"x":')}]}),
            _frame({"tool_calls": [{"index": 0, **_tool(tail, first=False)}]}),
            _frame({}, "tool_calls"),
        )
    else:
        body = json.loads(_completion_body(MODEL))
        choice = body["choices"][0]
        choice["finish_reason"] = "tool_calls"
        choice["message"].update(content=None, tool_calls=[_tool('{"x":' + tail)])
        wire = _Wire(_http_response(json.dumps(body).encode()))
    events = []
    if valid:
        result = await _consume(wire, stream, events)
        assert result.tool_calls == (ModelToolCall("lookup", {"x": 7}, "call_g9"),)
        if stream:
            parts = [e.tool_call_delta for e in events if e.event_type == Event.TOOL_CALL_DELTA]
            assert "".join(part.arguments_delta for part in parts) == '{"x":7}'
    else:
        with pytest.raises(ModelGatewayError) as caught:
            await _consume(wire, stream, events)
        assert caught.value.code == Code.MODEL_BAD_RESPONSE
        assert all(e.event_type != Event.COMPLETED for e in events)
    wire.sent()


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize(
    ("status", "code", "retryable"),
    [
        (307, Code.MODEL_TARGET_FORBIDDEN, False),
        (400, Code.MODEL_CONTEXT_LENGTH_EXCEEDED, False),
        (401, Code.MODEL_AUTH_FAILED, False),
        (429, Code.MODEL_RATE_LIMITED, True),
        (503, Code.MODEL_PROVIDER_UNAVAILABLE, True),
    ],
)
async def test_native_http_error_is_safe_and_single_dispatch(
    stream, status, code, retryable, caplog
):
    error = {"message": f"{DETAIL} {PROMPT} {_SYNTHETIC_SECRET}"}
    if status == 400:
        error["code"] = "context_length_exceeded"
    headers = [("Retry-After", "7"), ("Location", "https://other.invalid/")]
    wire = _Wire(
        _http_response(json.dumps({"error": error}).encode(), status=status, extra_headers=headers)
    )
    events = []
    with pytest.raises(ModelGatewayError) as caught:
        await _consume(wire, stream, events)
    assert events == []
    assert caught.value.code == code
    assert caught.value.retryable is retryable
    if status == 429:
        assert caught.value.retry_after_seconds == 7
    _safe(caught.value, caplog)
    wire.sent()


async def test_native_clean_http_eof_without_sse_terminal_is_not_success():
    wire = _sse(_frame({"content": "partial"}), done=False)
    events = []
    with pytest.raises(ModelGatewayError) as caught:
        await _consume(wire, True, events)
    assert caught.value.code == Code.MODEL_STREAM_INTERRUPTED
    assert [e.message_delta for e in events if e.message_delta] == ["partial"]
    assert all(e.event_type != Event.COMPLETED for e in events)
    wire.sent()


@pytest.mark.parametrize("case", ["invalid-json", "sse-error", "short-http", "identity-change"])
async def test_native_rejects_corrupt_success_without_disclosing_body(case, caplog):
    if case == "invalid-json":
        wire = _Wire(_http_response(b'{"choices":' + DETAIL.encode()))
    elif case == "sse-error":
        wire = _sse(_frame({"content": "visible"}), {"error": {"message": DETAIL}})
    elif case == "short-http":
        # A provider finish reason cannot repair a truncated HTTP entity.
        wire = _sse(_frame({"content": "visible"}), _frame({}, "stop"))
        wire.response = wire.response[:-10]
    else:
        wire = _sse(
            _frame({"tool_calls": [{"index": 0, **_tool('{"x":')}]}),
            _frame({"tool_calls": [{"index": 0, "id": DETAIL, **_tool("7}", first=False)}]}),
            _frame({}, "tool_calls"),
        )
    events = []
    with pytest.raises(ModelGatewayError) as caught:
        await _consume(wire, case != "invalid-json", events)
    assert all(e.event_type != Event.COMPLETED for e in events)
    assert DETAIL not in repr(events)
    _safe(caught.value, caplog)
    wire.sent()


@pytest.mark.parametrize("stream", [False, True])
async def test_native_read_timeout_before_headers_is_safe(stream, caplog, monkeypatch):
    async def timeout(*args, **kwargs):
        raise httpcore.ReadTimeout(DETAIL)

    monkeypatch.setattr(_Peer, "read", timeout)
    wire = _Wire(b"")
    with pytest.raises(ModelGatewayError) as caught:
        await _consume(wire, stream, [])
    assert caught.value.code == Code.MODEL_TIMEOUT
    assert caught.value.retryable
    _safe(caught.value, caplog)
    wire.sent()


@pytest.mark.parametrize("stream", [False, True])
async def test_native_cancel_during_body_read(stream):
    if stream:
        wire = _sse(_frame({"content": "visible"}), stall=True)
    else:
        wire = _Wire(_http_response(_completion_body(MODEL))[:-1], stall=True)
    events = []
    task = asyncio.create_task(_consume(wire, stream, events))
    try:
        async with asyncio.timeout(3):
            while not wire.streams and not task.done():
                await asyncio.sleep(0)
            if task.done():
                task.result()
            await wire.streams[0].waiting.wait()
        assert [e.message_delta for e in events if e.message_delta] == (
            ["visible"] if stream else []
        )
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 2)
    assert all(e.event_type != Event.COMPLETED for e in events)
    wire.sent()


@pytest.mark.parametrize("private_dns", [True, False])
async def test_native_denies_private_dns_or_mismatched_peer_before_post(private_dns):
    wire = _Wire(_http_response(_completion_body(MODEL)), peer="8.8.4.4")
    adapter, args = wire.call(address="127.0.0.1" if private_dns else "8.8.8.8")
    with pytest.raises(ModelGatewayError) as caught:
        await adapter.complete(*args)
    assert caught.value.code == Code.MODEL_TARGET_FORBIDDEN
    assert len(wire.connect_calls) == (0 if private_dns else 1)
    assert all(not peer.writes for peer in wire.streams)
