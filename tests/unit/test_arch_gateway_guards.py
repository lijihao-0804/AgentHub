import asyncio

import pytest

from packages.model_gateway.adapters.litellm import LiteLLMProviderAdapter
from packages.model_gateway.contracts import ModelMessage, ModelRequest, ModelToolCall
from packages.model_gateway.errors import ModelGatewayError, ModelGatewayErrorCode
from packages.model_gateway.gateway import ModelGatewayService
from tests.unit.test_litellm_adapter import FakeStreamClient, profile
from tests.unit.test_model_gateway_run_budget import (
    RecordingAttemptBudget,
    RecordingProvider,
    request,
    setup_chain,
)


def _fragment(call_id, name, arguments):
    function = {"name": name, "arguments": arguments}
    call = {"index": 0, "id": call_id, "function": function}
    return {"choices": [{"delta": {"tool_calls": [call]}}]}


def _stream(call_id, name):
    client = FakeStreamClient(
        [
            _fragment("call_A", "lookup", '{"query":'),
            _fragment(call_id, name, '"synthetic"}'),
            {"choices": [{"delta": {}, "finish_reason": "tool_calls"}]},
        ]
    )
    return LiteLLMProviderAdapter(client).stream(
        *profile("openai-compatible"), ModelRequest((ModelMessage("user", "task"),))
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(("call_id", "name"), [(None, None), ("", ""), ("call_A", "lookup")])
async def test_stream_preserves_tool_identity(call_id, name):
    events = [event async for event in _stream(call_id, name)]
    assert events[-1].response.tool_calls == (
        ModelToolCall("lookup", {"query": "synthetic"}, "call_A"),
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("call_id", "name"), [("call_B", None), (None, "other"), ("call_B", "other")]
)
async def test_stream_rejects_conflicting_identity_before_emitting_fragment(call_id, name):
    events = []
    with pytest.raises(ModelGatewayError) as caught:
        async for event in _stream(call_id, name):
            events.append(event)
    assert caught.value.code is ModelGatewayErrorCode.MODEL_BAD_RESPONSE
    assert len(events) == 1
    assert events[0].tool_call_delta.provider_tool_call_id == "call_A"


@pytest.mark.asyncio
async def test_repeated_cancellation_waits_for_one_unknown_settlement():
    context, repository, profiles = setup_chain()
    events = []
    entered, marking, release = asyncio.Event(), asyncio.Event(), asyncio.Event()

    class Provider(RecordingProvider):
        async def stream(self, profile, credential, request):
            self.events.append(("stream", profile.model))
            entered.set()
            await asyncio.Event().wait()
            yield

    class Budget(RecordingAttemptBudget):
        async def mark_unknown_outcome(self, reservation):
            marking.set()
            await release.wait()
            await super().mark_unknown_outcome(reservation)

    gateway = ModelGatewayService(repository, Provider(events), attempt_budget=Budget(events))
    stream = gateway.stream(context, profiles[0].id, request())
    task = asyncio.create_task(anext(stream))
    try:
        await asyncio.wait_for(entered.wait(), 2)
        task.cancel()
        await asyncio.wait_for(marking.wait(), 2)
        for _ in range(2):
            task.cancel()
            await asyncio.sleep(0)
        returned_early = task.done()
    finally:
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 2)
    assert not returned_early
    assert events == [
        ("reserve", "MAIN_MODEL"),
        ("stream", "primary"),
        ("unknown", "MAIN_MODEL"),
    ]
