"""Publication binds the worker's immutable chain independently of the controller."""

from copy import deepcopy
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from pydantic import ValidationError

from packages.agent_runtime.frozen import parse_frozen_agent_spec
from packages.agent_runtime.publish import AgentPublishService
from packages.agent_runtime.runtime_config import ResearchSubagentsConfig
from packages.core.canonical.json_hash import canonical_json_hash
from packages.core.errors.exceptions import AgentHubError
from tests.unit.test_agent_publish import _agent, _profile


@pytest.mark.asyncio
async def test_freeze_worker_separate_identity_and_reject_missing_or_substituted_profile():
    worker_id = uuid4()
    agent = _agent(
        runtime_config={
            "research_subagents": {
                "enabled": True,
                "worker_model_profile_id": str(worker_id),
                "worker_attempt_upper_bound_micro_usd": 500,
            }
        }
    )
    parent = _profile(profile_id=agent.model_profile_id, workspace_id=agent.workspace_id)
    worker = replace(parent, id=worker_id, model="flash", provider_credential_id=uuid4())
    service = AgentPublishService()
    service._resolve_model = AsyncMock(
        side_effect=[((profile,), {profile.id: "deepseek"}) for profile in (parent, worker)]
    )
    service._resolve_knowledge = AsyncMock(return_value=())
    service._resolve_tools = AsyncMock(return_value=())
    service._resolve_wiki_binding = AsyncMock(return_value=None)
    context = SimpleNamespace(workspace_id=str(agent.workspace_id))
    spec, digest = await service._resolve_draft_spec(None, context, agent)
    assert service._resolve_model.call_args.kwargs["profile_id"] == worker.id
    frozen = parse_frozen_agent_spec(spec, workspace_id=agent.workspace_id)
    assert frozen.model_plan.primary.id == parent.id
    assert frozen.worker_model_plan.primary.id == worker.id
    assert frozen.worker_model_plan.primary.model == "flash"
    assert frozen.runtime["research_subagents"]["worker_attempt_upper_bound_micro_usd"] == 500
    for version in (None, deepcopy(spec["model"])):
        broken = {**spec, "worker_model": version}
        assert canonical_json_hash(broken) != digest
        with pytest.raises(AgentHubError):
            parse_frozen_agent_spec(broken, workspace_id=agent.workspace_id)


@pytest.mark.parametrize(
    "changes",
    [
        {"worker_model_profile_id": "not a profile"},
        {"worker_attempt_upper_bound_micro_usd": False},
        {"worker_attempt_upper_bound_micro_usd": 0},
        {"worker_attempt_upper_bound_micro_usd": None},
    ],
)
def test_invalid_worker_budget_or_selector(changes):
    with pytest.raises(ValidationError):
        ResearchSubagentsConfig(enabled=True, **changes)
