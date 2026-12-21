"""G7: SDK chunks through LiteLLM, the frozen gateway and durable Run streaming."""

from copy import deepcopy
from dataclasses import replace
from uuid import UUID, uuid4

import pytest
from sqlalchemy import select

from apps.run_policies import run_policies
from packages.agent_runtime.models import AgentRun, AgentRunEvent, AgentVersion
from packages.agent_runtime.runtime import AgentRunService
from packages.core.canonical.json_hash import canonical_json_hash
from packages.model_gateway.adapters.litellm import LiteLLMProviderAdapter
from packages.model_gateway.contracts import (
    ModelToolDefinition,
    ResolvedModelExecutionPlan,
    RetryPolicy,
)
from packages.model_gateway.errors import ModelGatewayError, ModelGatewayErrorCode
from packages.model_gateway.gateway import ModelGatewayService, SqlAlchemyModelGateway
from packages.model_gateway.models import ModelProfile, ProviderCredential
from packages.tools.runtime import ToolRuntime
from tests.integration.test_m4d_streaming_budget import TEST_DATABASE_URL, _seed
from tests.integration.test_m4d_streaming_budget import db_factory as db_factory
from tests.integration.test_m4d_streaming_budget import migrated_database as migrated_database
from tests.support.ae6b_database_urls import require_isolated_test_database_url
from tests.unit.test_m4d_frozen_stream import frozen_profile, model_request, setup_profiles

pytestmark = pytest.mark.asyncio
if TEST_DATABASE_URL:
    require_isolated_test_database_url(TEST_DATABASE_URL)

MODES = ("eof", "disconnect", "stop", "tool")
INTERRUPTED = {"eof", "disconnect"}
PRIMARY = "deepseek/deepseek-chat"


def _chunk(reason=None, **delta):
    return {"choices": [{"index": 0, "delta": delta, "finish_reason": reason}]}


class _SDK:
    def __init__(self, mode):
        self.mode = mode
        self.models = []

    async def acompletion(self, *, model, stream, **kwargs):
        self.models.append(model)
        assert stream and kwargs["num_retries"] == 0
        if self.mode == "tool" and len(self.models) == 1:
            yield _chunk(
                tool_calls=[
                    {
                        "index": 0,
                        "id": "call-1",
                        "type": "function",
                        "function": {"name": "calculator", "arguments": '{"expression":"2+'},
                    }
                ]
            )
            yield _chunk(tool_calls=[{"index": 0, "function": {"arguments": '3"}'}}])
            yield _chunk("tool_calls")
            return
        yield _chunk(content="partial" if self.mode in INTERRUPTED else "5")
        if self.mode == "disconnect":
            raise ConnectionResetError("synthetic SDK disconnect")
        if self.mode != "eof":
            yield _chunk("stop")


@pytest.mark.parametrize("mode", MODES)
async def test_frozen_gateway_stream_from_sdk_chunks(mode):
    context, repository, primary, fallback, _, credential = setup_profiles()
    credential.provider = "deepseek"

    def profile(row, model):
        frozen = frozen_profile(row, provider=credential.provider, model=model)
        return replace(frozen, capabilities=replace(frozen.capabilities, tool_calling=True))

    plan = ResolvedModelExecutionPlan(
        primary=profile(primary, "deepseek-chat"),
        fallbacks=(profile(fallback, "deepseek-reasoner"),),
        retry_policy=RetryPolicy(max_attempts=2),
    )
    sdk = _SDK(mode)
    gateway = ModelGatewayService(repository, LiteLLMProviderAdapter(client=sdk))
    request = model_request()
    if mode == "tool":
        request = replace(request, tools=(ModelToolDefinition("calculator", {"type": "object"}),))
    events = []

    async def consume():
        async for event in gateway.stream_resolved(context, plan, request):
            events.append(event)

    if mode in INTERRUPTED:
        with pytest.raises(ModelGatewayError) as exc:
            await consume()
        assert exc.value.code == ModelGatewayErrorCode.MODEL_STREAM_INTERRUPTED
        assert [e.event_type.value for e in events] == ["message.delta"]
        assert events[0].message_delta == "partial"
    else:
        await consume()
        expected = ["tool_call.delta"] * 2 if mode == "tool" else ["message.delta"]
        assert [e.event_type.value for e in events] == [*expected, "completed"]
        response = events[-1].response
        if mode == "tool":
            (call,) = response.tool_calls
            assert response.finish_reason == "tool_calls"
            assert call.name == "calculator" and call.arguments == {"expression": "2+3"}
            assert call.provider_tool_call_id == "call-1"
        else:
            assert response.content == "5" and response.finish_reason == "stop"
    assert sdk.models == [PRIMARY]


async def _version_with_fallback(factory, *, tool):
    base = await _seed(factory, tool=tool)
    original = base["version"]
    spec = deepcopy(original.resolved_spec)
    model = spec["model"]
    async with factory() as session:
        credential = ProviderCredential(
            workspace_id=original.workspace_id,
            name=f"stream-{uuid4().hex}",
            provider="deepseek",
            secret="offline-fixture",
        )
        session.add(credential)
        await session.flush()
        profiles = []
        for name in ("deepseek-reasoner", "deepseek-chat"):
            profile = ModelProfile(
                workspace_id=original.workspace_id,
                provider_credential_id=credential.id,
                model=name,
                temperature=model["temperature"],
                max_tokens=model["max_tokens"],
                timeout_seconds=model["timeout_seconds"],
                capabilities=model["capabilities"],
                fallback_profile_id=profiles[0].id if profiles else None,
            )
            session.add(profile)
            await session.flush()
            profiles.append(profile)
        fallback, primary = profiles
        model.update(
            provider=credential.provider,
            credential_ref=str(credential.id),
            model=primary.model,
            profile_id=str(primary.id),
        )
        secondary = {
            k: v
            for k, v in model.items()
            if k not in {"fallback_chain", "fallback_profiles", "retry_policy"}
        }
        secondary.update(profile_id=str(fallback.id), model=fallback.model)
        model.update(
            fallback_chain=[str(fallback.id)],
            fallback_profiles=[secondary],
            retry_policy={"max_attempts": 2},
        )
        version = AgentVersion(
            workspace_id=original.workspace_id,
            agent_id=original.agent_id,
            version_number=original.version_number + 1,
            spec_schema_version=original.spec_schema_version,
            resolved_spec=spec,
            resolved_spec_hash=canonical_json_hash(spec),
            created_by=original.created_by,
        )
        session.add(version)
        await session.commit()
        return base["context"], version.id


@pytest.mark.integration
@pytest.mark.skipif(not TEST_DATABASE_URL, reason="isolated PostgreSQL required")
@pytest.mark.parametrize("mode", MODES)
async def test_run_stream_commits_only_proven_completion(db_factory, mode):
    context, version_id = await _version_with_fallback(db_factory, tool=mode == "tool")
    sdk = _SDK(mode)
    adapter = LiteLLMProviderAdapter(client=sdk)
    service = AgentRunService(
        db_factory,
        model_gateway_factory=lambda session: SqlAlchemyModelGateway(session, adapter),
        tool_runtime=ToolRuntime(session_factory=db_factory),
        **run_policies(),
    )
    events = [
        event
        async for event in service.stream(
            context, agent_version_id=version_id, input_text="Calculate 2+3"
        )
    ]
    types = [e.type.value for e in events]
    assert sdk.models == [PRIMARY] * (2 if mode == "tool" else 1)
    async with db_factory() as session:
        run = await session.get(AgentRun, UUID(str(events[0].run_id)))
        persisted = list(
            await session.scalars(
                select(AgentRunEvent)
                .where(AgentRunEvent.agent_run_id == run.id)
                .order_by(AgentRunEvent.sequence)
            )
        )
    terminals = [e for e in persisted if e.event_type in {"run.failed", "run.completed"}]
    assert len(terminals) == 1 and terminals[0].event_type == types[-1]
    assert run.completed_at is not None and run.execution_owner is None
    if mode in INTERRUPTED:
        assert [e.data["delta"] for e in events if e.type.value == "message.delta"] == ["partial"]
        assert types[-1] == "run.failed" and run.status == "FAILED"
        assert run.failure_code == events[-1].data["failure_code"] == "MODEL_STREAM_INTERRUPTED"
        assert terminals[0].payload["failure_code"] == run.failure_code
        assert run.final_output is None
        assert not {"message.completed", "run.completed"}.intersection(types)
        assert not any(e.event_type == "message.completed" for e in persisted)
    else:
        assert types[-1] == "run.completed" and run.status == "SUCCEEDED"
        assert run.final_output == events[-1].data["output"] == "5"
        if mode == "tool":
            assert types.count("tool.started") == types.count("tool.completed") == 1
