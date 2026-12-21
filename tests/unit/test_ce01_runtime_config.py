"""CE-01/TOOL-04 runtime opt-ins across draft, publication and replay."""

from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
from pydantic import ValidationError

from apps.api.schemas.agents import AgentPatchRequest, RuntimeConfigRequest
from packages.agent_runtime.frozen import parse_frozen_agent_spec
from packages.agent_runtime.publish import AgentPublishService, _validate_runtime_config
from packages.agent_runtime.tool_offload import DEFAULT_OFFLOAD_THRESHOLD_BYTES, MAX_OFFLOADED_BYTES
from packages.core.canonical.json_hash import canonical_json_hash
from packages.core.errors.exceptions import AgentHubError
from tests.unit.test_agent_publish import _agent, _profile, _spec

OFFLOAD = "tool_output_offload"
CALIBRATION = "token_calibration_enabled"


@pytest.mark.parametrize(
    ("settings", "expected"),
    [
        ({OFFLOAD: {"enabled": True}}, {OFFLOAD: {"enabled": True, "threshold_bytes": 8192}}),
        ({CALIBRATION: True}, {CALIBRATION: True}),
        *[
            (
                {OFFLOAD: {"enabled": True, "threshold_bytes": n}, CALIBRATION: True},
                {OFFLOAD: {"enabled": True, "threshold_bytes": n}, CALIBRATION: True},
            )
            for n in (1, 16384, 256000)
        ],
    ],
)
@pytest.mark.asyncio
async def test_patch_preflight_publish_and_frozen_roundtrip(settings, expected):
    agent = _agent()
    context = SimpleNamespace(
        workspace_id=str(agent.workspace_id), user_id=str(uuid4()), permissions={"agent_edit"}
    )
    profile = _profile(profile_id=agent.model_profile_id, workspace_id=agent.workspace_id)
    service = AgentPublishService()
    service._resolve_model = AsyncMock(return_value=((profile,), {profile.id: "deepseek"}))
    service._resolve_knowledge = AsyncMock(return_value=())
    service._resolve_wiki_binding = AsyncMock(return_value=None)
    session = Mock(
        scalar=AsyncMock(side_effect=[agent, agent, agent, None]),
        scalars=AsyncMock(return_value=[]),
        refresh=AsyncMock(),
        commit=AsyncMock(),
    )
    patch = AgentPatchRequest.model_validate({"runtime_config": settings})
    await service.update_draft(session, context, agent.id, patch.model_dump(exclude_unset=True))
    preview = await service.preflight(session, context, agent.id)
    published = await service.publish(session, context, agent.id)
    version = session.add.call_args.args[0]
    spec = version.resolved_spec
    assert preview["resolved_spec"] == spec
    assert (
        preview["resolved_spec_hash"] == published.resolved_spec_hash == canonical_json_hash(spec)
    )
    frozen = parse_frozen_agent_spec(spec, workspace_id=agent.workspace_id)
    service.get_version = AsyncMock(return_value=version)
    derived = await service.derive_draft_values(session, context, agent.id, version.id)
    for runtime in (
        RuntimeConfigRequest.model_validate(settings).model_dump(exclude_none=True),
        agent.runtime_config,
        spec["runtime"],
        frozen.runtime,
        derived["values"]["runtime_config"],
    ):
        assert {k: runtime[k] for k in (OFFLOAD, CALIBRATION) if k in runtime} == expected
    without = deepcopy(spec)
    for key in expected:
        without["runtime"].pop(key)
    assert canonical_json_hash(without) != published.resolved_spec_hash


def test_default_threshold_is_canonical_and_frozen_parsing_is_non_mutating():
    assert DEFAULT_OFFLOAD_THRESHOLD_BYTES == 8192
    assert MAX_OFFLOADED_BYTES == 256000
    agent = _agent(runtime_config={OFFLOAD: {"enabled": True}})
    spec = _spec(agent)
    agent.runtime_config[OFFLOAD]["threshold_bytes"] = 8192
    assert canonical_json_hash(_spec(agent)) == canonical_json_hash(spec)
    agent.runtime_config[OFFLOAD]["threshold_bytes"] = 8193
    assert canonical_json_hash(_spec(agent)) != canonical_json_hash(spec)
    del spec["runtime"][OFFLOAD]["threshold_bytes"]
    frozen = parse_frozen_agent_spec(spec, workspace_id=agent.workspace_id)
    assert frozen.runtime[OFFLOAD] == {"enabled": True, "threshold_bytes": 8192}
    assert spec["runtime"][OFFLOAD] == {"enabled": True}


def test_disabled_and_legacy_hashes_and_frozen_input_are_preserved():
    agent = _agent()
    legacy = _spec(agent)
    assert not {OFFLOAD, CALIBRATION}.intersection(legacy["runtime"])
    disabled = {OFFLOAD: {"enabled": False, "threshold_bytes": 42}, CALIBRATION: False}
    agent.runtime_config = disabled
    assert canonical_json_hash(_spec(agent)) == canonical_json_hash(legacy)
    explicit = deepcopy(legacy)
    explicit["runtime"].update(disabled)
    before = canonical_json_hash(explicit)
    for spec in (legacy, explicit):
        frozen = parse_frozen_agent_spec(spec, workspace_id=agent.workspace_id)
        assert not {OFFLOAD, CALIBRATION}.intersection(frozen.runtime)
    assert canonical_json_hash(explicit) == before


@pytest.mark.parametrize(
    "settings",
    [
        *[{CALIBRATION: x} for x in (None, 0, 1, "true", "false", {}, [])],
        *[
            {OFFLOAD: x}
            for x in (None, False, [], {}, {"threshold_bytes": 1}, {"enabled": True, "extra": 1})
        ],
        *[{OFFLOAD: {"enabled": x}} for x in (None, 1, 0, "true", "false")],
        *[
            {OFFLOAD: {"enabled": True, "threshold_bytes": x}}
            for x in (None, True, False, 1.0, "8192", -1, 0, 256001)
        ],
        {OFFLOAD: {"enabled": False, "threshold_bytes": 0}},
    ],
)
def test_invalid_opt_ins_rejected_at_all_boundaries(settings):
    with pytest.raises(ValidationError):
        RuntimeConfigRequest.model_validate(settings)
    with pytest.raises(AgentHubError) as draft:
        _validate_runtime_config(settings)
    assert draft.value.code == "INVALID_AGENT_CONFIG"
    agent = _agent()
    spec = _spec(agent)
    spec["runtime"].update(settings)
    with pytest.raises(AgentHubError) as frozen:
        parse_frozen_agent_spec(spec, workspace_id=agent.workspace_id)
    assert frozen.value.code == "AGENT_VERSION_MODEL_BINDING_INVALID"


@pytest.mark.asyncio
@pytest.mark.parametrize("identity", ["read_artifact", "read_tool_artifact"])
async def test_readback_identity_reserved_only_when_enabled(identity):
    service = AgentPublishService()
    agent = _agent()
    spec = {
        "kind": "builtin",
        "identity": identity,
        "description": "Bound tool",
        "input_schema": {"type": "object"},
        "effect": "READ",
        "risk_level": "LOW",
        "approval_policy": "NEVER",
        "timeout_seconds": 30,
    }
    tool = SimpleNamespace(id=uuid4(), enabled=True)
    revision = SimpleNamespace(id=uuid4(), spec=spec, spec_hash=canonical_json_hash(spec))
    binding = SimpleNamespace(tool_id=tool.id, tool_revision_id=revision.id)
    session = Mock(
        scalars=AsyncMock(return_value=[binding]),
        scalar=AsyncMock(side_effect=[tool, revision] * 3),
    )
    for settings in ({}, {OFFLOAD: {"enabled": False}, CALIBRATION: True}):
        agent.runtime_config = settings
        assert await service._resolve_tools(session, Mock(), agent, wiki_bound=False)
    agent.runtime_config = {OFFLOAD: {"enabled": True}}
    with pytest.raises(AgentHubError) as error:
        await service._resolve_tools(session, Mock(), agent, wiki_bound=False)
    assert error.value.code == "DUPLICATE_TOOL_IDENTITY"
