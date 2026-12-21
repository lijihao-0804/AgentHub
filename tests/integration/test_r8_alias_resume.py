"""A remote tool's display name cannot turn it into a trusted knowledge reader."""

import pytest

from apps.run_policies import run_policies
from packages.agent_runtime.adapters.langgraph import LangGraphCheckpointAdapter
from packages.agent_runtime.models import AgentRun
from packages.agent_runtime.runtime import AgentRunService
from packages.approvals import ApprovalDecisionStatus, ApprovalService
from packages.core.config.settings import Settings
from packages.evaluation.approval_adapter import ApprovalEvidence
from packages.mcp.runtime import McpToolExecutor
from packages.model_gateway.contracts import ModelResponse, ModelToolCall
from packages.tools.actions import ActionRuntime
from packages.tools.runtime import ToolRuntime
from tests.integration import test_review_research_profile_pg as literature
from tests.integration.test_m4d_streaming_budget import ScriptedStreamGateway
from tests.integration.test_m5a_approval_runtime import TEST_DATABASE_URL
from tests.integration.test_m5a_approval_runtime import db_factory as db_factory
from tests.integration.test_m5a_approval_runtime import migrated_database as migrated_database

pytestmark = literature.pytestmark


@pytest.mark.parametrize("name", ["search_knowledge", "query_wiki"])
async def test_approved_mcp_alias_uses_remote_grants(db_factory, monkeypatch, name):
    monkeypatch.setattr(literature, "SEARCH_PAPERS", name)
    base = await literature._seed_literature(db_factory, monkeypatch, approval=True)
    ctx = base["context"].model_copy(
        update={
            "permissions": frozenset({"workspace_read", "tool_run", "agent_run", "approve_action"})
        }
    )
    remote = literature.OfflineLiterature()
    executor = McpToolExecutor(
        db_factory,
        settings=Settings(testing=True, environment="test", mcp_connection_qps=0),
        adapter=remote,
    )
    proposal = ModelResponse(
        content="",
        provider="fake",
        model="frozen-model-a",
        tool_calls=(ModelToolCall(name, dict(literature.ARGUMENTS)),),
    )
    gateway = ScriptedStreamGateway([], sync_responses=[proposal])
    approvals = ApprovalService(db_factory, approval_evidence=ApprovalEvidence())
    service = AgentRunService(
        db_factory,
        model_gateway_factory=lambda _: gateway,
        tool_runtime=ToolRuntime(session_factory=db_factory, mcp_handler=executor.execute_read),
        approval_service=approvals,
        action_runtime=ActionRuntime(session_factory=db_factory),
        checkpoint_adapter=LangGraphCheckpointAdapter(TEST_DATABASE_URL),
        **run_policies(),
    )
    actor = service._authoritative_run_context

    async def scoped(*args, **kwargs):
        current = await actor(*args, **kwargs)
        return current.model_copy(update={"permissions": current.permissions - {"knowledge_run"}})

    monkeypatch.setattr(service, "_authoritative_run_context", scoped)
    waiting = await service.run(ctx, agent_version_id=base["version"].id, input_text="Find papers")
    assert waiting.status == "WAITING_APPROVAL" and not remote.calls
    async with db_factory() as session:
        run = await session.get(AgentRun, waiting.run_id)
        approval_id = run.waiting_approval_id
    await approvals.decide(ctx, approval_id, decision=ApprovalDecisionStatus.APPROVED)
    result = await service.resume(ctx, run_id=run.id, approval_id=approval_id)
    assert result.status == "SUCCEEDED", result.failure_code
    assert remote.calls == [(name, literature.ARGUMENTS, None)]
    assert len(gateway.requests) == 2
