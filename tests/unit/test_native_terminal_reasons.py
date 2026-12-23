"""Native JSON and SSE terminal decisions, with a synthetic HTTP transport."""

import json

import pytest

from packages.model_gateway.contracts import ModelStreamEventType
from packages.model_gateway.errors import ModelGatewayError, ModelGatewayErrorCode
from tests.unit.test_native_stream_g2 import DONE, USAGE, Wire, collect, delta, event, setup_wire

pytestmark = pytest.mark.asyncio


async def _read(stream, reason, seen, *, message=None):
    message = {"content": "partial"} if message is None else message
    if stream:
        wire = Wire(
            delta(**message),
            event(choices=[{"delta": {}, "finish_reason": reason}]),
            event(choices=[], usage=USAGE),
            DONE,
        )
    else:
        choice = {"message": message, "finish_reason": reason}
        wire = Wire(json.dumps({"choices": [choice], "usage": USAGE}).encode())
    adapter, args, sent = setup_wire(wire)
    try:
        if not stream:
            return await adapter.complete(*args)
        async for item in adapter.stream(*args):
            seen.append(item.event_type)
        return item.response
    finally:
        assert len(sent) == 1 and wire.closed


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize(
    "reason",
    ["error", "ERROR", " \tErRoR\n", "insufficient_system_resource", "failed", "unknown", " "],
)
async def test_invalid_terminal_never_completes_partial_output(stream, reason):
    seen = []
    with pytest.raises(ModelGatewayError) as caught:
        await _read(stream, reason, seen)
    assert caught.value.code == ModelGatewayErrorCode.MODEL_BAD_RESPONSE
    assert seen == ([ModelStreamEventType.MESSAGE_DELTA] if stream else [])


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize(
    "reason", [None, "stop", "length", "content_filter", "refusal", "function_call"]
)
async def test_known_terminal_is_preserved(stream, reason):
    response = await _read(stream, reason, [])
    assert response.finish_reason == reason and response.content == "partial"


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("reason", [" LENGTH ", " Refusal ", "CONTENT_FILTER"])
async def test_non_success_reasons_reach_semantic_checks(stream, reason):
    response = await _read(stream, reason, [])
    assert response.finish_reason == reason.strip().lower()


async def test_error_event_cannot_disguise_itself_as_a_normal_choice():
    with pytest.raises(ModelGatewayError) as caught:
        await collect(delta(content="partial"), b"event:  ERROR \r\n", delta(content="bad"), DONE)
    assert caught.value.code == ModelGatewayErrorCode.MODEL_BAD_RESPONSE


@pytest.mark.parametrize("reason", ["length", "content_filter", "refusal"])
async def test_later_stop_cannot_override_non_success(reason):
    items = await collect(
        event(choices=[{"delta": {"content": "partial"}, "finish_reason": reason}]),
        event(choices=[{"delta": {}, "finish_reason": "stop"}]),
        DONE,
    )
    assert items[-1].response.finish_reason == reason


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("reason", [" REFUSAL ", "Content_Filter"])
async def test_refusal_remains_incompatible_with_tool_calls(stream, reason):
    call = {"id": "call1", "function": {"name": "lookup", "arguments": "{}"}}
    seen = []
    with pytest.raises(ModelGatewayError) as caught:
        await _read(stream, reason, seen, message={"tool_calls": [call]})
    assert caught.value.code == ModelGatewayErrorCode.MODEL_BAD_RESPONSE
    assert ModelStreamEventType.COMPLETED not in seen
