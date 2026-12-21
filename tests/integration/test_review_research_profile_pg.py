"""Drive the actual run consumers through to an offline literature search."""

import json
from uuid import uuid4

import pytest

from apps.literature_mcp.fixture_client import FixtureOpenAlexClient
from apps.literature_mcp.server import (
    SEARCH_INPUT_SCHEMA,
    SEARCH_PAPERS,
    _search,
    bind_research_profile,
)
from apps.run_policies import run_policies
from apps.worker.tasks import agent_runs as worker
from packages.agent_runtime.adapters.langgraph import LangGraphCheckpointAdapter
from packages.agent_runtime.models import AgentRun
from packages.agent_runtime.runtime import AgentRunService
from packages.approvals import ApprovalDecisionStatus, ApprovalExecutionStatus, ApprovalService
from packages.approvals.models import Approval
from packages.control_plane.models import OrganizationMembership, WorkspaceMembership
from packages.core.config.settings import Settings
from packages.evaluation.approval_adapter import ApprovalEvidence
from packages.mcp.client import DispatchState, McpCallOutcome, McpCallStatus
from packages.mcp.models import McpAuthType, McpConnection
from packages.mcp.runtime import McpToolExecutor
from packages.model_gateway.contracts import (
    ModelResponse,
    ModelStreamEvent,
    ModelStreamEventType,
    ModelToolCall,
)
from packages.tools.actions import ActionRuntime
from packages.tools.runtime import ToolRuntime
from tests.integration.test_m4c_agent_runtime import _seed
from tests.integration.test_m4d_streaming_budget import ScriptedStreamGateway, _message_script
from tests.integration.test_m5a_approval_runtime import TEST_DATABASE_URL
from tests.integration.test_m5a_approval_runtime import db_factory as db_factory
from tests.integration.test_m5a_approval_runtime import migrated_database as migrated_database

pytestmark = [
    pytest.mark.integration,
    pytest.mark.asyncio,
    pytest.mark.skipif(not TEST_DATABASE_URL, reason="isolated PostgreSQL required"),
]

ENDPOINT = "https://literature.example.test/mcp"
ARGUMENTS = {"query": "agent evaluation", "limit": 5}


class OfflineLiterature:
    """Replace only MCP transport. Profile selection still runs in the literature tool."""

    def __init__(self):
        self.calls = []
        self.searches = []

    async def call_tool(self, target, secret, *, tool_name, arguments, context_headers=None, **kw):
        profile = (context_headers or {}).get("X-AgentHub-Research-Profile")
        self.calls.append((tool_name, dict(arguments), profile))
        client = FixtureOpenAlexClient()
        with bind_research_profile(profile):
            result = await _search(client, client, dict(arguments))
        self.searches.append((result["research_profile"], result["sources_searched"][0]))
        return McpCallOutcome(
            McpCallStatus.OK, DispatchState.DEFINITE_RESPONSE, data={"content": ["Search complete"]}
        )


async def _seed_literature(factory, monkeypatch, *, approval):
    connection_id = uuid4()
    spec = {
        "kind": "mcp",
        "identity": SEARCH_PAPERS,
        "description": "Search literature",
        "input_schema": SEARCH_INPUT_SCHEMA,
        "effect": "READ",
        "risk_level": "LOW",
        "approval_policy": "ALWAYS" if approval else "NEVER",
        "mcp": {"connection_id": str(connection_id), "tool_name": SEARCH_PAPERS},
    }
    policy = {
        "audience": "literature",
        "key_version": "v1",
        "fields": ["workspace_id", "research_profile"],
    }
    async with factory() as session:
        base = await _seed(session, label=uuid4().hex, tool_spec=spec)
        session.add(
            McpConnection(
                id=connection_id,
                workspace_id=base["workspace_id"],
                name="Offline literature",
                endpoint_url=ENDPOINT,
                auth_type=McpAuthType.NONE,
                context_policy={"enabled": True, **policy},
                enabled=True,
                created_by=base["user"].id,
            )
        )
        await session.commit()
    grant = {
        **policy,
        "workspace_id": str(base["workspace_id"]),
        "connection_id": str(connection_id),
        "endpoint_url": ENDPOINT,
        "secret": uuid4().hex,
    }
    monkeypatch.setenv("AGENTHUB_MCP_CONTEXT_GRANTS", json.dumps([grant]))
    return base


async def _downgrade_to_viewer(factory, base):
    async with factory() as session:
        actor = base["user"].id
        org = base["organization_id"]
        membership = await session.get(OrganizationMembership, (org, actor))
        membership.role = "MEMBER"
        session.add(
            WorkspaceMembership(
                organization_id=org, workspace_id=base["workspace_id"], user_id=actor, role="VIEWER"
            )
        )
        await session.commit()


@pytest.mark.parametrize(
    ("path", "revoke"),
    [
        ("local", False),
        ("worker", False),
        ("resume", False),
        ("local", True),
        ("worker", True),
        ("resume", True),
    ],
    ids=[
        "local",
        "first-delivery",
        "approved-read",
        "revoked-before-local",
        "revoked-before-delivery",
        "revoked-before-resume",
    ],
)
async def test_persisted_profile_reaches_literature_under_current_grants(
    db_factory, monkeypatch, path, revoke
):
    approval = path == "resume"
    base = await _seed_literature(db_factory, monkeypatch, approval=approval)
    settings = Settings(testing=True, environment="test", mcp_connection_qps=0)
    remote = OfflineLiterature()
    proposal = ModelResponse(
        content="",
        provider="fake",
        model="frozen-model-a",
        tool_calls=(ModelToolCall(SEARCH_PAPERS, dict(ARGUMENTS)),),
    )
    gateway = ScriptedStreamGateway(
        [
            [ModelStreamEvent(event_type=ModelStreamEventType.COMPLETED, response=proposal)],
            _message_script("Search complete"),
        ]
    )

    def build(settings, factory):
        executor = McpToolExecutor(factory, settings=settings, adapter=remote)
        return AgentRunService(
            factory,
            model_gateway_factory=lambda _: gateway,
            tool_runtime=ToolRuntime(session_factory=factory, mcp_handler=executor.execute_read),
            approval_service=ApprovalService(factory, approval_evidence=ApprovalEvidence()),
            action_runtime=ActionRuntime(session_factory=factory),
            checkpoint_adapter=LangGraphCheckpointAdapter(TEST_DATABASE_URL) if approval else None,
            **run_policies(),
        )

    # Each delivery gets a new service. Neither the builder nor the queue payload
    # carries the original request context, actor permissions or profile.
    monkeypatch.setattr(worker, "_build_service", build)
    service = build(settings, db_factory)
    context = base["context"].model_copy(update={"research_profile": "biomed"})
    version_id = base["version"].id
    run = await service.prepare_stream(
        context, agent_version_id=version_id, input_text="Find papers"
    )
    async with db_factory() as session:
        stored = await session.get(AgentRun, run.id)
        assert stored.status == "RUNNING" and stored.research_profile == "biomed"

    if revoke and not approval:
        await _downgrade_to_viewer(db_factory, base)
    if path == "local":
        # The caller still has stale grants but no profile. Only the stored
        # Run and current membership can supply the correct pair.
        async for _ in service.stream(
            base["context"],
            agent_version_id=version_id,
            input_text=run.input_text,
            prepared_run=stored,
        ):
            pass
    else:
        await worker._execute_agent_run(
            settings,
            workspace_id=base["workspace_id"],
            run_id=run.id,
            request_id="review-initial-delivery",
            session_factory=db_factory,
        )

    if approval:
        async with db_factory() as session:
            waiting = await session.get(AgentRun, run.id)
            assert waiting.status == "WAITING_APPROVAL", waiting.failure_code
            approval_id = waiting.waiting_approval_id
            pending = await session.get(Approval, approval_id)
            assert pending.canonical_arguments == ARGUMENTS
        assert not remote.calls and len(gateway.requests) == 1
        approver = base["context"].model_copy(
            update={"permissions": frozenset({"workspace_read", "approve_action"})}
        )
        await ApprovalService(db_factory, approval_evidence=ApprovalEvidence()).decide(
            approver, approval_id, decision=ApprovalDecisionStatus.APPROVED
        )
        if revoke:
            await _downgrade_to_viewer(db_factory, base)
        await worker._resume_agent_run(settings, run.id, approval_id, session_factory=db_factory)

    async with db_factory() as session:
        final = await session.get(AgentRun, run.id)
        assert final.research_profile == "biomed"
        if approval:
            action = await session.get(Approval, approval_id)
            assert action.decision_status == ApprovalDecisionStatus.APPROVED
            assert action.execution_status == (
                ApprovalExecutionStatus.NOT_STARTED if revoke else ApprovalExecutionStatus.SUCCEEDED
            )
        if revoke:
            assert final.status == "NEEDS_ATTENTION"
            assert final.failure_code == "RUN_ACTOR_ACCESS_REVOKED"
            assert not final.resume_pending
            assert len(gateway.requests) == (1 if approval else 0)
            assert not remote.calls
        else:
            assert final.status == "SUCCEEDED", final.failure_code
            assert remote.calls == [(SEARCH_PAPERS, ARGUMENTS, "biomed")]
            assert remote.searches == [("biomed", "europepmc")]
