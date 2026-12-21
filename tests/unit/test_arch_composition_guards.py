"""E01: direct clients rely on the Run service to wire its default tool runtime."""

from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest

from apps.run_policies import run_policies
from packages.agent_runtime.memory_tools import thread_history_search_definition
from packages.agent_runtime.runtime import AgentRunService
from packages.core.errors.exceptions import AgentHubError
from packages.evaluation.tool_adapter import ToolPolicy
from packages.tools.dispatch_policy import DispatchRequest


@pytest.mark.asyncio
async def test_default_tool_runtime_rejects_missing_policy_before_evaluation_dispatch():
    session = AsyncMock()
    session.scalar.return_value = None
    session.execute.return_value = Mock()
    session.execute.return_value.all.return_value = []
    factory = Mock(return_value=nullcontext(session))
    request = DispatchRequest(
        context=SimpleNamespace(workspace_id=str(uuid4()), execution_origin="EVALUATION"),
        agent_run_id=uuid4(),
        definition=thread_history_search_definition(),
        arguments={"query": "test"},
        source="tool_runtime",
        execution_id="read-1",
        logical_action_id=None,
    )

    policies = run_policies()
    service = AgentRunService(factory, summary_request_counter=None, **policies)
    assert isinstance(policies["tool_policy"], ToolPolicy)
    assert service.tool_runtime.tool_policy is policies["tool_policy"]
    # A wired policy reaches the binding check. No case authorizes legacy fallback.
    with pytest.raises(AgentHubError) as unbound:
        await service.tool_runtime._evaluation_pep(request)
    assert unbound.value.code == "EVALUATION_BINDING_MISSING"
    factory.assert_called_once_with()
    session.commit.assert_not_awaited()

    # Omit only the tool policy, retaining origin governance and snapshot pricing.
    missing = Mock(side_effect=AssertionError("policy required before session access"))
    unwired = AgentRunService(
        missing,
        summary_request_counter=None,
        run_governance=policies["run_governance"],
        snapshot_pricing=policies["snapshot_pricing"],
    )
    with pytest.raises(AgentHubError) as denied:
        await unwired.tool_runtime._evaluation_pep(request)
    assert denied.value.code == "EVALUATION_DISPATCH_DENIED"
    missing.assert_not_called()
