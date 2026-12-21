"""D03: compare actual gateway inputs with the admitted tool exchange."""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest

from packages.agent_runtime.context_budget import ContextBudgetConfig, ContextCategory
from packages.agent_runtime.runtime_projection import _bounded_tool_result
from packages.core.canonical.json_hash import canonical_json
from packages.core.errors.exceptions import AgentHubError
from packages.model_gateway.adapters.litellm import LiteLLMProviderAdapter
from packages.model_gateway.contracts import (
    ModelMessage,
    ModelRequest,
    ModelToolCall,
    ModelToolDefinition,
)
from packages.model_gateway.errors import ModelGatewayError, ModelGatewayErrorCode
from packages.tools.audit import safe_tool_metadata
from packages.tools.contracts import ToolResult
from packages.tools.projections import argument_summary, validate_evidence, validate_summary
from packages.tools.runtime import ToolRuntime
from tests.unit.test_litellm_adapter import FakeCompletionClient, FakeStreamClient, profile
from tests.unit.test_m4d_context_budget import _policy


async def _send(request, *, stream, calls=None):
    message = {"content": "ok"} if calls is None else {"tool_calls": calls}
    reason = "stop" if calls is None else "tool_calls"
    model, credential = profile("openai-compatible")
    if stream:
        client = FakeStreamClient(
            [
                {"choices": [{"delta": message}]},
                {"choices": [{"delta": {}, "finish_reason": reason}]},
            ]
        )
        async for _ in LiteLLMProviderAdapter(client).stream(model, credential, request):
            pass
    else:
        client = FakeCompletionClient({"choices": [{"message": message, "finish_reason": reason}]})
        await LiteLLMProviderAdapter(client).complete(model, credential, request)
    return client.calls[0]


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
async def test_admission_and_gateway_share_detached_tool_inputs_and_bounded_output(stream):
    arguments = {"z": [2, {"query": '路径\\中文\n"🙂"'}], "a": True}
    schema = {"type": "object", "properties": {"z": {"type": "array"}}}
    expected_args, expected_schema = map(canonical_json, (arguments, schema))
    call = ModelToolCall("lookup", arguments, "provider-42")
    declaration = ModelToolDefinition("lookup", schema, "查询")
    result = ToolResult.success({"value": "汉" * 800 + "PRIVATE_TAIL"})
    content = canonical_json(_bounded_tool_result(result))
    admitted = _policy(
        context=2000,
        max_tokens=1,
        config=ContextBudgetConfig(reserved_output_tokens=1, max_tool_result_tokens=160),
    ).admit(
        (
            ModelMessage("user", "task"),
            ModelMessage("assistant", tool_calls=(call,)),
            ModelMessage("tool", content, name="lookup", tool_call_id="provider-42"),
        ),
        [
            ContextCategory.CURRENT_USER_TASK,
            ContextCategory.CONVERSATION,
            ContextCategory.TOOL_RESULT,
        ],
        [None, "exchange", "exchange"],
        [declaration],
    )
    # Neither the model response object nor the schema owner can grow an admitted request.
    arguments["z"][1]["query"] = "PRIVATE_MUTATION" * 300
    schema["properties"]["z"]["description"] = "PRIVATE_MUTATION"
    sent = await _send(ModelRequest(admitted.messages, admitted.tool_definitions), stream=stream)
    user, assistant, output = sent["messages"]
    replay = assistant["tool_calls"][0]
    tool = sent["tools"][0]["function"]
    assert replay["id"] == output["tool_call_id"] == "provider-42"
    assert replay["function"]["arguments"] == expected_args
    assert canonical_json(tool["parameters"]) == declaration.parameters_json() == expected_schema
    assert output["content"] == admitted.messages[-1].content
    assert json.loads(output["content"])["trust"] == "UNTRUSTED"
    assert "PRIVATE_TAIL" not in output["content"]
    fields = (
        user["content"],
        replay["id"],
        replay["function"]["name"],
        replay["function"]["arguments"],
        output["tool_call_id"],
        output["name"],
        output["content"],
        tool["name"],
        tool["description"],
        canonical_json(tool["parameters"]),
    )
    assert sum(map(len, fields)) == admitted.usage.estimated_input_after


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize(
    "raw",
    [
        '{"nested":{"x":"PRIVATE","x":2}}',
        '{"x":NaN}',
        '{"x":1e999}',
        '{"x":"\\ud800"}',
    ],
)
async def test_ambiguous_or_unencodable_provider_arguments_are_not_replayed(stream, raw):
    calls = [{"index": 0, "id": "c", "function": {"name": "lookup", "arguments": raw}}]
    with pytest.raises(ModelGatewayError) as caught:
        await _send(ModelRequest((ModelMessage("user", "task"),)), stream=stream, calls=calls)
    assert caught.value.code is ModelGatewayErrorCode.MODEL_BAD_RESPONSE
    assert "PRIVATE" not in str(caught.value)


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
async def test_invalid_sdk_argument_containers_do_not_become_executable_calls(stream):
    invalid = {"query": "PRIVATE"} if stream else {"nested": {7: "PRIVATE"}}
    calls = [{"index": 0, "id": "c", "function": {"name": "lookup", "arguments": invalid}}]
    with pytest.raises(ModelGatewayError) as caught:
        await _send(ModelRequest((ModelMessage("user", "task"),)), stream=stream, calls=calls)
    assert caught.value.code is ModelGatewayErrorCode.MODEL_BAD_RESPONSE
    assert "PRIVATE" not in str(caught.value)


@pytest.mark.asyncio
async def test_tool_trace_and_audit_filter_keys_even_before_resolution():
    factory = MagicMock()
    factory.return_value.__aenter__.return_value.scalar = AsyncMock(return_value=None)
    trace, audit = AsyncMock(), AsyncMock()
    runtime = ToolRuntime(session_factory=factory, trace_sink=trace, audit_sink=audit)
    context = SimpleNamespace(workspace_id=str(uuid4()), permissions=set())
    request = dict(
        context=context,
        agent_version_id=uuid4(),
        tool_identity="lookup",
        tool_call_id="id",
        arguments={"query": "PRIVATE_VALUE", "PRIVATE_KEY@example.test": 123},
    )
    with pytest.raises(AgentHubError) as denied:
        await runtime.execute(**request)
    assert denied.value.code == "FORBIDDEN"
    factory.assert_not_called()
    trace.start_span.assert_not_awaited()
    context.permissions.add("tool_run")
    result = await runtime.execute(**request)
    assert result.error_code == "AGENT_VERSION_NOT_FOUND"
    for attributes in (
        trace.start_span.await_args.args[1],
        trace.start_span.return_value.end.await_args.kwargs["attributes"],
        audit.record.await_args.kwargs["metadata"],
    ):
        assert attributes["argument_keys"] == ["query"]
        assert "PRIVATE" not in repr(attributes)


def test_audit_and_event_projections_do_not_expose_dynamic_keys_or_shadow_fields():
    args = {"query": "PRIVATE_VALUE", "PRIVATE_KEY@example.test": 123, "token": "PRIVATE"}
    metadata = safe_tool_metadata({"argument_keys": list(args), "body": args})
    assert metadata == {"argument_keys": ["query"]}
    assert "PRIVATE" not in argument_summary(args)
    with pytest.raises(ValueError):
        validate_summary('{"fields":{"query":"PRIVATE"},"fields":{},"hidden_count":0}')
    with pytest.raises(ValueError):
        validate_evidence(
            '[{"chunk_id":"PRIVATE","chunk_id":"safe",'
            '"snapshot_id":"00000000-0000-0000-0000-000000000001",'
            '"knowledge_base_id":"00000000-0000-0000-0000-000000000002",'
            '"document_revision_id":"00000000-0000-0000-0000-000000000003"}]'
        )
