"""Offline completion evidence at the LiteLLM adapter boundary."""

import json

import pytest

from packages.model_gateway.adapters.litellm.adapter import LiteLLMProviderAdapter, _StreamEnd
from packages.model_gateway.contracts import ModelMessage, ModelRequest, ModelStreamEventType
from packages.model_gateway.egress import ProviderEgressPolicy
from packages.model_gateway.errors import ModelGatewayError, ModelGatewayErrorCode
from tests.unit.test_litellm_adapter import FakeCompletionClient, FakeStreamClient, profile
from tests.unit.test_provider_http_egress import (
    _forbid_real_network,  # noqa: F401
    _http_response,
    _profile,
    _RecordingFactory,
    _Resolver,
    _stop_litellm_logging_worker,  # noqa: F401
    _stream_body,
)

TEXT = {"choices": [{"delta": {"content": "part"}, "finish_reason": None}]}
USAGE = {"prompt_tokens": 2, "completion_tokens": 1, "total_tokens": 3}
STOP = {"choices": [{"delta": {}, "finish_reason": "stop"}]}
TRAILER = {"choices": [], "usage": USAGE}
REQUEST = ModelRequest(messages=(ModelMessage("user", "synthetic"),))


def tool(args, first=False):
    function = {"arguments": args}
    if first:
        function["name"] = "lookup"
    return {"choices": [{"delta": {"tool_calls": [{"index": 0, "function": function}]}}]}


@pytest.mark.asyncio
@pytest.mark.parametrize("sync", [False, True])
@pytest.mark.parametrize(
    "chunks",
    [
        [TEXT],
        [dict(TEXT, usage=USAGE)],
        [TEXT, {"choices": []}],
        [TEXT, {"choices": [], "usage": {}}],
        [TEXT, TRAILER, TEXT],
        [tool('{"x":', True)],
        [tool('{"x":', True), tool("1}")],
    ],
)
async def test_silent_end_does_not_complete_visible_fragments(sync, chunks):
    client = FakeCompletionClient(iter(chunks)) if sync else FakeStreamClient(chunks)
    events = []
    with pytest.raises(ModelGatewayError) as error:
        async for event in LiteLLMProviderAdapter(client).stream(
            *profile("openai-compatible"), REQUEST
        ):
            events.append(event)
    assert error.value.code == ModelGatewayErrorCode.MODEL_STREAM_INTERRUPTED
    assert events and all(e.response is None for e in events)


@pytest.mark.asyncio
async def test_tool_fragments_with_explicit_usage_trailer_and_null_reason():
    client = FakeStreamClient([tool('{"x":', True), tool("1}"), TRAILER])
    events = [e async for e in LiteLLMProviderAdapter(client).stream(*profile(), REQUEST)]
    assert [e.event_type for e in events] == [
        ModelStreamEventType.TOOL_CALL_DELTA,
        ModelStreamEventType.TOOL_CALL_DELTA,
        ModelStreamEventType.USAGE,
        ModelStreamEventType.COMPLETED,
    ]
    assert events[-1].response.finish_reason is None
    assert events[-1].response.tool_calls[0].arguments == {"x": 1}


@pytest.mark.asyncio
async def test_synthetic_stop_and_usage_cannot_prove_completion():
    class Wrapper:
        received_finish_reason = None

        def __iter__(self):
            return iter([TEXT, STOP, TRAILER])

    adapter = LiteLLMProviderAdapter(FakeCompletionClient(Wrapper()))
    with pytest.raises(ModelGatewayError) as error:
        async for event in adapter.stream(*profile(), REQUEST):
            assert event.event_type == ModelStreamEventType.MESSAGE_DELTA
    assert error.value.code == ModelGatewayErrorCode.MODEL_STREAM_INTERRUPTED


@pytest.mark.asyncio
async def test_explicit_transport_failure_never_emits_completion():
    async def broken():
        yield TEXT
        raise ConnectionError("synthetic-private-failure")

    adapter = LiteLLMProviderAdapter(FakeCompletionClient(broken()))
    with pytest.raises(ModelGatewayError) as error:
        async for event in adapter.stream(*profile(), REQUEST):
            assert event.event_type == ModelStreamEventType.MESSAGE_DELTA
    assert "synthetic-private" not in str(error.value)


@pytest.mark.parametrize("newline", [b"\r", b"\r\n", b"\n"])
def test_bounded_event_parser_handles_split_utf8_and_multiline_data(newline):
    end = _StreamEnd()
    end.http = True
    chunk = json.dumps(STOP, ensure_ascii=False).replace("{}", '{"content":"正文"}')
    first, second = chunk.split("[", 1)
    body = newline.join(
        [b": [DONE]", b"data: " + first.encode(), b"data: [" + second.encode(), b"", b""]
    )
    for byte in body:
        end.feed(bytes([byte]))
    assert end.reason and not end.done


def test_oversized_or_incomplete_events_cannot_smuggle_a_marker():
    end = _StreamEnd()
    end.feed(b"data: " + b"x" * (end._LIMIT + 1) + b"\ndata: [DONE]\n\n")
    assert not end.done
    end.feed(b"data: [DONE]\n")
    assert not end.done
    end.feed(b"\n")
    assert end.done


def test_lost_marker_delta_fails_even_after_genuine_done():
    end = _StreamEnd()
    end.http = True
    end.feed(b'data: {"choices":[{"delta":{"content":"quoted data: [DONE]"}}]}\n\ndata: [DONE]\n\n')
    assert not end.confirmed(None, ["earlier"], {})


@pytest.mark.asyncio
@pytest.mark.parametrize("trailer", ["done", "usage"])
async def test_deepseek_preserves_quoted_marker_in_full_text(trailer):
    model = "deepseek-chat"
    first, _, marker, _ = _stream_body(model).split(b"\n\n")
    text = first.replace(b"streamed", b"literal data: [DONE]")
    tail = first.replace(b"streamed", b" tail")
    usage = dict(json.loads(first[6:]), **TRAILER)
    terminal = marker if trailer == "done" else b"data: " + json.dumps(usage).encode()
    body = b"\n\n".join([first, text, tail, terminal, b""])
    factory = _RecordingFactory(_http_response(body, content_type="text/event-stream"))
    adapter = LiteLLMProviderAdapter(
        egress_policy=ProviderEgressPolicy(resolver=_Resolver(("8.8.8.8",))),
        egress_transport_factory=factory,
    )
    route = _profile("deepseek", base_url="https://compatible.example/v1", model=model)
    events = [e async for e in adapter.stream(*route, REQUEST)]
    assert events[-1].response.content == "streamedliteral data: [DONE] tail"
    assert events[-1].response.finish_reason is None
