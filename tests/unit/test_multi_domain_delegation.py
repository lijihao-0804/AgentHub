from copy import deepcopy
from dataclasses import replace
from unittest.mock import AsyncMock

import pytest
from pydantic import ValidationError

from apps.api.schemas.agents import RuntimeConfigRequest
from packages.agent_runtime.frozen import parse_frozen_agent_spec
from packages.agent_runtime.publish import _validate_runtime_config
from packages.agent_runtime.research_subagents import (
    DELEGATE_RESEARCH_SUBTASKS,
    ResearchSubagentOrchestrator,
    build_research_subagent_templates,
)
from packages.agent_runtime.runtime_domains import ResearchPolicy
from packages.core.errors.exceptions import AgentHubError
from packages.tools.contracts import ToolApprovalPolicy, ToolEffect, ToolRisk
from tests.unit.test_agent_publish import _agent, _spec
from tests.unit.test_research_multi_agent import _tool_def
from tests.unit.test_research_runtime import RESPONSE

TEMPLATES = [
    {
        "template_id": "ops",
        "system_prompt": "Check service health.",
        "allowed_tools": ["get_status"],
    },
    {"template_id": "analytics", "system_prompt": "Compare load.", "allowed_tools": ["read_load"]},
]
CONFIG = {"enabled": True, "templates": TEMPLATES}
TOOLS = {k: _tool_def(k) for k in ("get_status", "read_load", "other")}


def test_publication_registers_declared_roles_only():
    request = RuntimeConfigRequest(subagents=CONFIG)
    agent = _agent(runtime_config=_validate_runtime_config(request.model_dump(exclude_none=True)))
    frozen = parse_frozen_agent_spec(_spec(agent), workspace_id=agent.workspace_id)
    catalog = dict(TOOLS)
    ResearchPolicy.register(frozen, catalog)
    schema = catalog[DELEGATE_RESEARCH_SUBTASKS].input_schema
    assert schema["properties"]["subtasks"]["items"]["properties"]["role"]["enum"] == [
        "analytics",
        "ops",
    ]
    bad = deepcopy(CONFIG)
    bad["templates"][0]["allowed_tools"] = [DELEGATE_RESEARCH_SUBTASKS]
    with pytest.raises(ValidationError):
        RuntimeConfigRequest(subagents=bad)
    for conflict in (
        {"support_answer_policy": "support_facts_v1"},
        {"research_subagents": {"enabled": True}},
    ):
        with pytest.raises(AgentHubError):
            _validate_runtime_config({"subagents": CONFIG, **conflict})


@pytest.mark.parametrize(
    "kwargs",
    [
        {"risk_level": ToolRisk.HIGH},
        {"approval_policy": ToolApprovalPolicy.ALWAYS},
        {"effect": ToolEffect.WRITE},
    ],
)
def test_worker_cannot_inherit_approval_authority(kwargs):
    unsafe = {**TOOLS, "get_status": replace(TOOLS["get_status"], **kwargs)}
    with pytest.raises(ValueError):
        build_research_subagent_templates(unsafe, templates_config=TEMPLATES)


@pytest.mark.asyncio
async def test_simple_tasks_stay_local_parallel_tasks_get_only_their_declared_tools():
    model = AsyncMock(return_value=RESPONSE)
    worker = ResearchSubagentOrchestrator(
        parent_tools=TOOLS, model_call=model, tool_executor=AsyncMock(), parent_constraints=CONFIG
    )
    first = {"role": "ops", "objective": "Inspect service health"}
    assert (await worker.execute({"subtasks": [first]})).error_code == "SINGLE_GOAL_DELEGATION"
    assert (
        await worker.execute({"subtasks": [first, first]})
    ).error_code == "SINGLE_GOAL_DELEGATION"
    model.assert_not_awaited()
    await worker.execute(
        {"subtasks": [first, {"role": "analytics", "objective": "Compare peak load"}]}
    )
    assert sorted(
        tuple(tool.name for tool in call.args[0].tools) for call in model.await_args_list
    ) == [("get_status",), ("read_load",)]
