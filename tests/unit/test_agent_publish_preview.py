from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
from pydantic import ValidationError

from apps.api.routes.agents import AgentPublishRequest, preflight_agent, publish_agent
from packages.agent_runtime.publish import AgentPublishService
from packages.core.canonical.json_hash import canonical_json_hash
from packages.core.config.settings import Settings
from packages.core.errors.exceptions import AgentHubError


@pytest.fixture
def publication():
    agent = SimpleNamespace(id=uuid4(), workspace_id=uuid4(), updated_at=datetime.now(UTC))
    context = SimpleNamespace(
        workspace_id=str(agent.workspace_id), permissions={"agent_edit"}, user_id=str(uuid4())
    )
    publisher = AgentPublishService(settings=Settings(_env_file=None))
    publisher._load_agent = AsyncMock(return_value=agent)
    spec = {"spec_schema_version": 2, "model": {"temperature": "0.1"}, "prompt": "original"}

    async def resolve(*args, share_lock=True):
        snapshot = dict(spec)
        return snapshot, canonical_json_hash(snapshot)

    publisher._resolve_draft_spec = AsyncMock(side_effect=resolve)
    session = Mock(scalar=AsyncMock(return_value=1), commit=AsyncMock())

    def add(version):
        version.id = uuid4()
        version.created_at = datetime.now(UTC)

    session.add.side_effect = add
    return (agent.workspace_id, agent.id, context, session, publisher), spec


@pytest.mark.asyncio
@pytest.mark.parametrize("change", [{"prompt": "edited"}, {"model": {"temperature": "0.4"}}])
async def test_stale_confirmation_stops_before_version_allocation(publication, change):
    args, spec = publication
    preview = await preflight_agent(*args)
    spec.update(change)
    payload = AgentPublishRequest(expected_resolved_spec_hash=preview.resolved_spec_hash)
    with pytest.raises(AgentHubError) as error:
        await publish_agent(*args, payload=payload)
    assert (error.value.status_code, error.value.code) == (409, "AGENT_PREFLIGHT_STALE")
    session = args[3]
    session.scalar.assert_not_awaited()
    session.add.assert_not_called()
    session.commit.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["confirmed", "empty", "omitted"])
async def test_publish_uses_single_final_resolution_and_supports_legacy(publication, mode):
    args, spec = publication
    preview = await preflight_agent(*args)
    spec["model"] = spec.pop("model")
    kwargs = {}
    if mode == "confirmed":
        kwargs["payload"] = AgentPublishRequest(
            expected_resolved_spec_hash=preview.resolved_spec_hash
        )
    elif mode == "empty":
        kwargs["payload"] = AgentPublishRequest()
    result = await publish_agent(*args, **kwargs)
    session, publisher = args[3:]
    assert publisher._resolve_draft_spec.await_count == 2
    assert publisher._load_agent.await_args.kwargs == {"for_update": True}
    version = session.add.call_args.args[0]
    assert version.resolved_spec == preview.resolved_spec
    assert result.resolved_spec_hash == preview.resolved_spec_hash == canonical_json_hash(spec)
    session.commit.assert_awaited_once()


@pytest.mark.parametrize("value", [None, "", 1, "a" * 63, "A" * 64, "z" * 64])
def test_explicit_invalid_confirmation_cannot_become_unconditional(value):
    with pytest.raises(ValidationError):
        AgentPublishRequest(expected_resolved_spec_hash=value)
