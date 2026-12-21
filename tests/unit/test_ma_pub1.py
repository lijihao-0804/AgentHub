"""Production research opt-in from HTTP payload through frozen tool registration."""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from pydantic import ValidationError

from apps.api.schemas.agents import AgentCreateRequest, AgentPatchRequest, RuntimeConfigRequest
from packages.agent_runtime.frozen import parse_frozen_agent_spec
from packages.agent_runtime.publish import (
    AgentPublishService,
    _draft_runtime_from_version,
    _validate_runtime_config,
)
from packages.agent_runtime.research_subagents import DELEGATE_RESEARCH_SUBTASKS
from packages.agent_runtime.runtime_domains import ResearchPolicy
from packages.core.canonical.json_hash import canonical_json_hash
from packages.core.errors.exceptions import AgentHubError
from tests.unit.test_agent_publish import _agent, _spec
from tests.unit.test_research_multi_agent import _tool_def


def test_api_publish_freeze_and_register():
    block = {
        "enabled": True,
        "constraints": ["English"],
        "must_include": ["DOI"],
        "exclude": ["news"],
        "scope": "2024",
        "parent_budget_micro_usd": 900000,
        "max_steps_per_worker": 6,
        "per_worker_timeout_seconds": 12.5,
    }
    config = {"research_subagents": block, "working_state_enabled": True}
    agent = _agent(name="Research")
    create = AgentCreateRequest(
        name=agent.name,
        system_prompt=agent.system_prompt,
        model_profile_id=agent.model_profile_id,
        runtime_config=config,
    )
    patch = AgentPatchRequest(runtime_config=config).model_dump(exclude_unset=True)
    assert patch["runtime_config"] == config
    agent.runtime_config = _validate_runtime_config(
        create.runtime_config.model_dump(exclude_none=True)
    )
    published = json.loads(json.dumps(_spec(agent)))
    frozen = parse_frozen_agent_spec(published, workspace_id=agent.workspace_id)
    assert frozen.runtime["working_state_enabled"] is True
    assert frozen.runtime["research_subagents"] == block
    tools = {"search_knowledge": _tool_def("search_knowledge")}
    ResearchPolicy.register(frozen, tools)
    assert DELEGATE_RESEARCH_SUBTASKS in tools
    agent.runtime_config = _draft_runtime_from_version(published["runtime"])
    assert _spec(agent)["runtime"]["research_subagents"] == block
    before = canonical_json_hash(published)
    published["runtime"]["research_subagents"]["constraints"].append("recent")
    assert canonical_json_hash(published) != before
    assert frozen.runtime["research_subagents"] == block


@pytest.mark.parametrize("policy", [{}, {"support_answer_policy": "support_facts_v1"}])
def test_omitted_and_disabled_are_canonical_and_do_not_register(policy):
    agent = _agent(runtime_config=policy)
    legacy = _spec(agent)
    agent.runtime_config = {**policy, "research_subagents": {"enabled": False}}
    assert _spec(agent)["runtime"] == legacy["runtime"]
    frozen = parse_frozen_agent_spec(legacy, workspace_id=agent.workspace_id)
    assert "research_subagents" not in frozen.runtime
    tools = {"search_knowledge": _tool_def("search_knowledge")}
    ResearchPolicy.register(frozen, tools)
    assert DELEGATE_RESEARCH_SUBTASKS not in tools


def test_defaults_are_frozen_and_need_research_tools():
    agent = _agent(runtime_config={"research_subagents": {"enabled": True}})
    published = _spec(agent)
    block = published["runtime"]["research_subagents"]
    assert block["parent_budget_micro_usd"] == 2_000_000
    assert block["max_steps_per_worker"] == 4
    assert block["per_worker_timeout_seconds"] == 45
    tools = {}
    ResearchPolicy.register(
        parse_frozen_agent_spec(published, workspace_id=agent.workspace_id), tools
    )
    assert not tools


@pytest.mark.parametrize(
    "block",
    [
        None,
        True,
        [],
        {},
        {"enabled": 1},
        {"enabled": "true"},
        {"enabled": False, "exclude": [" "]},
        *[
            {"enabled": True, key: value}
            for key, value in [
                ("unknown", True),
                ("scope_hint", "x"),
                ("scope", None),
                ("scope", []),
                ("scope", "x" * 401),
                ("constraints", "x"),
                ("constraints", [1]),
                ("constraints", ["x"] * 13),
                ("must_include", ["x" * 401]),
                ("exclude", [None]),
                ("exclude", ["\x00"]),
                ("parent_budget_micro_usd", True),
                ("parent_budget_micro_usd", 0),
                ("parent_budget_micro_usd", 100_000_001),
                ("max_steps_per_worker", 7),
                ("max_steps_per_worker", 1.0),
                ("per_worker_timeout_seconds", "45"),
                ("per_worker_timeout_seconds", False),
                ("per_worker_timeout_seconds", float("nan")),
                ("per_worker_timeout_seconds", float("inf")),
                ("per_worker_timeout_seconds", 0.01),
                ("per_worker_timeout_seconds", 121),
            ]
        ],
    ],
)
def test_invalid_settings_rejected_at_all_boundaries(block):
    _assert_rejected({"research_subagents": block})


def test_support_cannot_enable_research():
    _assert_rejected(
        {
            "research_subagents": {"enabled": True},
            "support_answer_policy": "support_facts_v1",
        }
    )


def _assert_rejected(config):
    with pytest.raises(ValidationError):
        RuntimeConfigRequest.model_validate(config)
    with pytest.raises(AgentHubError):
        _validate_runtime_config(config)
    agent = _agent()
    forged = _spec(agent)
    forged["runtime"].update(config)
    with pytest.raises(AgentHubError):
        parse_frozen_agent_spec(forged, workspace_id=agent.workspace_id)


@pytest.mark.asyncio
async def test_tool_binding_cannot_bypass_opt_in():
    spec = {
        "identity": DELEGATE_RESEARCH_SUBTASKS,
        "kind": "builtin",
        "input_schema": {"type": "object"},
        "effect": "READ",
        "risk_level": "LOW",
        "approval_policy": "NEVER",
    }
    session = AsyncMock()
    session.scalars.return_value = [SimpleNamespace(tool_id=uuid4(), tool_revision_id=None)]
    session.scalar.side_effect = [
        SimpleNamespace(enabled=True),
        SimpleNamespace(spec=spec, spec_hash=canonical_json_hash(spec)),
    ]
    with pytest.raises(AgentHubError) as exc:
        await AgentPublishService()._resolve_tools(session, None, _agent(), wiki_bound=False)
    assert exc.value.code == "DUPLICATE_TOOL_IDENTITY"
