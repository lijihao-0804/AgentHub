"""Exercise the Coach execution guard without a database or model call."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest

from apps.api.coach_auth import CoachAccess
from apps.api.coach_version import require_coach_version
from packages.agent_runtime.models import AgentVersion
from packages.agent_runtime.publish import _resolved_spec
from packages.core.canonical.json_hash import canonical_json_hash
from packages.core.errors.exceptions import AgentHubError
from tests.unit.test_agent_publish import _agent, _profile

pytestmark = pytest.mark.asyncio


def _pin(monkeypatch, version):
    version.resolved_spec_hash = canonical_json_hash(version.resolved_spec)
    monkeypatch.setenv("AGENTHUB_COACH_VERSION_ID", str(version.id))
    monkeypatch.setenv("AGENTHUB_COACH_SPEC_HASH", version.resolved_spec_hash)


@pytest.fixture
def published(monkeypatch):
    agent = _agent()
    profile = _profile(profile_id=agent.model_profile_id, workspace_id=agent.workspace_id)
    spec = _resolved_spec(agent=agent, model=((profile,), {profile.id: "fake"}), tools=())
    version = AgentVersion(
        id=uuid4(),
        workspace_id=agent.workspace_id,
        agent_id=agent.id,
        spec_schema_version=spec["spec_schema_version"],
        resolved_spec=spec,
    )
    _pin(monkeypatch, version)
    access = CoachAccess(SimpleNamespace(workspace_id=str(agent.workspace_id)), uuid4(), agent.id)
    factory = MagicMock()
    factory.return_value.__aenter__.return_value.scalar = AsyncMock(return_value=version)
    return factory, access, version


async def test_publication_and_legacy_seed(published, monkeypatch):
    factory, access, version = published
    await require_coach_version(factory, access, version.id)
    # test_m4c_agent_runtime._seed predates the knowledge_bindings projection.
    version.spec_schema_version = 1
    version.resolved_spec.update(
        spec_schema_version=1,
        runtime={},
        retrieval={"knowledge_binding_mode": "PINNED", "knowledge_snapshots": []},
    )
    _pin(monkeypatch, version)
    await require_coach_version(factory, access, version.id)


async def test_previous_version_is_only_available_for_bound_replay(published, monkeypatch):
    factory, access, version = published
    monkeypatch.setenv("AGENTHUB_COACH_VERSION_ID", str(uuid4()))
    monkeypatch.setenv("AGENTHUB_COACH_SPEC_HASH", "1" * 64)
    monkeypatch.setenv("AGENTHUB_COACH_REPLAY_VERSION_ID", str(version.id))
    monkeypatch.setenv("AGENTHUB_COACH_REPLAY_SPEC_HASH", version.resolved_spec_hash)
    with pytest.raises(AgentHubError):
        await require_coach_version(factory, access, version.id)
    await require_coach_version(factory, access, version.id, attached_replay=True)
    monkeypatch.setenv("AGENTHUB_COACH_REPLAY_SPEC_HASH", "2" * 64)
    with pytest.raises(AgentHubError):
        await require_coach_version(factory, access, version.id, attached_replay=True)


@pytest.mark.parametrize("field", ["VERSION_ID", "SPEC_HASH"])
@pytest.mark.parametrize("value", [None, "invalid", "mismatch"])
async def test_missing_invalid_or_changed_pin(published, monkeypatch, field, value):
    factory, access, version = published
    name = f"AGENTHUB_COACH_{field}"
    if value is None:
        monkeypatch.delenv(name)
    else:
        if value == "mismatch":
            value = str(uuid4()) if field == "VERSION_ID" else "a" * 64
        monkeypatch.setenv(name, value)
    with pytest.raises(AgentHubError) as error:
        await require_coach_version(factory, access, version.id)
    assert error.value.status_code == 503


@pytest.mark.parametrize("field", ["missing", "workspace_id", "agent_id", "id", "spec", "schema"])
async def test_wrong_row_or_invalid_integrity(published, field):
    factory, access, version = published
    resolved_id = version.id
    if field == "missing":
        factory.return_value.__aenter__.return_value.scalar.return_value = None
    elif field == "spec":
        version.resolved_spec["prompt"]["system_prompt"] = "changed"
    elif field == "schema":
        version.spec_schema_version += 1
    else:
        setattr(version, field, uuid4())
    with pytest.raises(AgentHubError) as error:
        await require_coach_version(factory, access, resolved_id)
    assert error.value.status_code == 503


@pytest.mark.parametrize(
    ("path", "value"),
    [
        ("tools", [{"effect": "READ"}]),
        ("wiki_binding", {}),
        ("memory_extractor", {}),
        ("worker_model", {}),
        ("runtime.memory", {"long_term_memory": True}),
        ("runtime.memory", {"thread_history_search": True}),
        ("runtime.subagents", {"enabled": True}),
        ("runtime.research_subagents", {"enabled": True}),
        ("runtime.summary_policy", {}),
        ("runtime.history_policy", {}),
        ("runtime.working_state_enabled", True),
        ("runtime.tool_output_offload", {"enabled": True}),
        ("runtime.deferred_tool_threshold", 1),
        ("runtime.unknown_feature", True),
        ("retrieval.knowledge_snapshot_ids", [str(uuid4())]),
        (
            "retrieval.knowledge_snapshots",
            [{"snapshot_id": str(uuid4()), "snapshot_hash": "a" * 64}],
        ),
        (
            "retrieval.knowledge_bindings",
            [{"knowledge_base_id": str(uuid4()), "binding_mode": "LATEST"}],
        ),
        ("model.profile_id", "invalid"),
    ],
)
async def test_reject_even_if_rehashed_and_pinned(published, monkeypatch, path, value):
    factory, access, version = published
    target = version.resolved_spec
    *parents, key = path.split(".")
    for parent in parents:
        target = target[parent]
    target[key] = value
    _pin(monkeypatch, version)
    with pytest.raises(AgentHubError) as error:
        await require_coach_version(factory, access, version.id)
    assert error.value.status_code == 503


async def test_additional_adapter_release_replay_pin_cannot_enable_generation(
    published, monkeypatch
):
    factory, access, version = published
    monkeypatch.setenv("AGENTHUB_COACH_VERSION_ID", str(uuid4()))
    monkeypatch.setenv("AGENTHUB_COACH_REPLAY_VERSION_ID", str(uuid4()))
    key = "AGENTHUB_COACH_REPLAY_PINS"
    pin = f"{version.id}:{version.resolved_spec_hash}"
    monkeypatch.setenv(key, pin)
    await require_coach_version(factory, access, version.id, attached_replay=True)
    with pytest.raises(AgentHubError):
        await require_coach_version(factory, access, version.id)
    for invalid in [pin + "," + pin, pin + "0", str(version.id), pin + ",x" * 16]:
        monkeypatch.setenv(key, invalid)
        with pytest.raises(AgentHubError):
            await require_coach_version(factory, access, version.id, attached_replay=True)
    monkeypatch.setenv(key, pin)
    monkeypatch.setenv("AGENTHUB_COACH_REPLAY_VERSION_ID", str(version.id))
    monkeypatch.setenv("AGENTHUB_COACH_REPLAY_SPEC_HASH", "0" * 64)
    with pytest.raises(AgentHubError):
        await require_coach_version(factory, access, version.id, attached_replay=True)
