"""Enhancement 3C: an imported WRITE tool goes through approval, like any other.

A remote WRITE is not a new kind of thing. It waits for the same approval, is
claimed through the same row, and is executed by the same ActionRuntime that
runs ``create_ticket``. What differs is only what an unanswered call means: a
local action that was cancelled did not happen, while a remote one may have.

The remote here counts how often it was actually asked to act. That count is
the assertion that matters in every test below — especially the one where the
answer is lost, where it must stay at one no matter how many times the run is
resumed.
"""

from __future__ import annotations

import asyncio
import os
from contextlib import asynccontextmanager
from typing import Any
from uuid import uuid4

import anyio
import httpx2
import mcp_types
import pytest
import pytest_asyncio
from alembic import command
from alembic.config import Config
from mcp import Client
from mcp.server.lowlevel.server import Server
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from apps.run_policies import run_policies
from packages.agent_runtime.adapters.langgraph import LangGraphCheckpointAdapter
from packages.agent_runtime.models import AgentRun
from packages.agent_runtime.runtime import AgentRunService
from packages.approvals import (
    ApprovalDecisionStatus,
    ApprovalExecutionStatus,
    ApprovalService,
)
from packages.control_plane.audit import AuditLog
from packages.core.config.settings import Settings, get_settings
from packages.core.database import create_database
from packages.evaluation.approval_adapter import ApprovalEvidence
from packages.mcp.client import McpClientAdapter, McpConnectionTarget
from packages.mcp.models import McpAuthType, McpConnection
from packages.mcp.runtime import McpActionExecutor, McpToolExecutor
from packages.model_gateway.contracts import ModelResponse, ModelToolCall
from packages.tools.actions import ActionRuntime
from packages.tools.models import Customer, Ticket
from tests.integration.test_m4c_agent_runtime import _seed

TEST_DATABASE_URL = os.environ.get("AGENTHUB_TEST_DATABASE_URL", "").strip()
pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(
        not TEST_DATABASE_URL,
        reason="Set AGENTHUB_TEST_DATABASE_URL to run Enhancement 3C approval tests.",
    ),
]

ENDPOINT = "https://remote.example.test/mcp"
TOOL_IDENTITY = "crm_refund_customer"
REMOTE_TOOL = "refund_customer"
ARGUMENTS = {"customer_ref": "cust-1", "amount": "12.50"}
INPUT_SCHEMA = {
    "type": "object",
    "properties": {"customer_ref": {"type": "string"}, "amount": {"type": "string"}},
    "required": ["customer_ref", "amount"],
    "additionalProperties": False,
}


def async_database_url(database_url: str) -> str:
    if database_url.startswith("postgresql://"):
        return database_url.replace("postgresql://", "postgresql+asyncpg://", 1)
    return database_url


@pytest.fixture(scope="session")
def migrated_database() -> None:
    previous = os.environ.get("AGENTHUB_DATABASE_URL")
    os.environ["AGENTHUB_DATABASE_URL"] = TEST_DATABASE_URL
    get_settings.cache_clear()
    try:
        command.upgrade(Config("alembic.ini"), "head")
        yield
    finally:
        if previous is None:
            os.environ.pop("AGENTHUB_DATABASE_URL", None)
        else:
            os.environ["AGENTHUB_DATABASE_URL"] = previous
        get_settings.cache_clear()


@pytest_asyncio.fixture
async def db_factory(migrated_database: None) -> async_sessionmaker[AsyncSession]:
    del migrated_database
    engine, factory = create_database(async_database_url(TEST_DATABASE_URL))
    try:
        yield factory
    finally:
        await engine.dispose()


def settings() -> Settings:
    return Settings(testing=True, environment="test", credential_master_key="integration-key")


def write_spec(connection_id: Any) -> dict[str, Any]:
    return {
        "kind": "mcp",
        "identity": TOOL_IDENTITY,
        "description": "Refund a customer in the CRM.",
        "input_schema": INPUT_SCHEMA,
        "effect": "WRITE",
        "risk_level": "HIGH",
        "approval_policy": "ALWAYS",
        "timeout_seconds": 30,
        "mcp": {
            "connection_id": str(connection_id),
            "tool_name": REMOTE_TOOL,
            "output_schema": None,
        },
    }


class Remote:
    """An in-process MCP server that records every act it was asked to perform."""

    def __init__(self, *, lose_answer: bool = False, cancel_after_dispatch: bool = False) -> None:
        self.lose_answer = lose_answer
        self.cancel_after_dispatch = cancel_after_dispatch
        self.call_count = 0
        self.adapters: list[McpClientAdapter] = []
        self.opened = 0
        self.closed_by_owner = 0
        self.seen_arguments: list[dict[str, Any]] = []

    async def _on_call_tool(self, _ctx, params) -> mcp_types.CallToolResult:
        self.call_count += 1
        self.seen_arguments.append(dict(params.arguments or {}))
        return mcp_types.CallToolResult(
            content=[mcp_types.TextContent(text="refund-9001")],
            structuredContent=None,
            isError=False,
        )

    async def _on_list_tools(self, _ctx, _params) -> mcp_types.ListToolsResult:
        return mcp_types.ListToolsResult(
            tools=[mcp_types.Tool(name=REMOTE_TOOL, inputSchema=INPUT_SCHEMA)], nextCursor=None
        )

    def action_executor(self, factory: async_sessionmaker[AsyncSession]) -> McpActionExecutor:
        server = Server(
            "fake-crm",
            version="1.0.0",
            on_call_tool=self._on_call_tool,
            on_list_tools=self._on_list_tools,
        )
        lose_answer = self.lose_answer
        cancel_after_dispatch = self.cancel_after_dispatch

        @asynccontextmanager
        async def client_factory(_target, _secret, observation):
            owner = asyncio.current_task()
            async with Client(server, cache=None) as client:
                self.opened += 1
                if cancel_after_dispatch:
                    yield _CancelledAfterDispatch(client, observation)
                elif lose_answer:
                    yield _LostAnswer(client, observation)
                else:
                    yield client
            if asyncio.current_task() is owner:
                self.closed_by_owner += 1

        config = settings()
        adapter = McpClientAdapter(settings=config, client_factory=client_factory)
        self.adapters.append(adapter)
        return McpActionExecutor(
            McpToolExecutor(
                factory,
                settings=config,
                adapter=adapter,
            )
        )


@pytest_asyncio.fixture
async def remote():
    server = Remote()
    yield server
    # Each service restart creates its own pool. Drain all owners before loop teardown.
    async with asyncio.timeout(10):
        await asyncio.gather(*(adapter.aclose() for adapter in server.adapters))
    assert server.opened == server.closed_by_owner


class _LostAnswer:
    """A client whose request reaches the server but whose reply never returns.

    This is the case the whole design exists for: the remote genuinely acted,
    and the connection died before we learned that it had. Nothing local can
    distinguish it from a request that never arrived, which is exactly why the
    answer must be "we do not know" rather than "it failed".
    """

    def __init__(self, inner: Any, observation: Any) -> None:
        self._inner = inner
        self._observation = observation

    async def call_tool(self, name: str, arguments: dict[str, Any]) -> Any:
        self._observation.mark_dispatched()
        await self._inner.call_tool(name, arguments)
        raise httpx2.ReadError("the connection was reset before the response was read")


class _CancelledAfterDispatch:
    """A client whose task is cancelled once the request is already in flight.

    Cancellation is not an ``Exception``, so it travels by a different route
    than every other failure and can walk past a handler that only catches
    Exception. The remote has still been asked to act, so the only honest
    answer is the same one a lost reply gets.
    """

    def __init__(self, inner: Any, observation: Any) -> None:
        self._inner = inner
        self._observation = observation

    async def call_tool(self, name: str, arguments: dict[str, Any]) -> Any:
        self._observation.mark_dispatched()
        await self._inner.call_tool(name, arguments)
        raise anyio.get_cancelled_exc_class()()


class ScriptedGateway:
    """A model that asks for the remote refund once, then answers."""

    def __init__(self) -> None:
        self.responses = [
            ModelResponse(
                content="",
                provider="fake",
                model="frozen-model-a",
                tool_calls=(
                    ModelToolCall(
                        name=TOOL_IDENTITY,
                        arguments=dict(ARGUMENTS),
                        provider_tool_call_id="call-1",
                    ),
                ),
            ),
            ModelResponse(content="Refunded.", provider="fake", model="frozen-model-a"),
        ]
        self.calls = 0

    async def generate_resolved(self, context, plan, request):
        del context, plan, request
        response = self.responses[min(self.calls, len(self.responses) - 1)]
        self.calls += 1
        return response


async def published(
    factory: async_sessionmaker[AsyncSession], *, enabled: bool = True
) -> dict[str, Any]:
    """Seed a workspace whose published agent version binds one remote WRITE."""

    connection_id = uuid4()
    async with factory() as session:
        base = await _seed(session, label=uuid4().hex, tool_spec=write_spec(connection_id))
        session.add(
            McpConnection(
                id=connection_id,
                workspace_id=base["workspace_id"],
                name=f"crm-{uuid4().hex[:8]}",
                endpoint_url=ENDPOINT,
                auth_type=McpAuthType.NONE,
                enabled=enabled,
                created_by=base["user"].id,
            )
        )
        await session.commit()
    base["connection_id"] = connection_id
    base["context"] = base["context"].model_copy(
        update={
            "permissions": frozenset({"agent_run", "tool_run", "workspace_read", "approve_action"})
        }
    )
    return base


def service(
    factory: async_sessionmaker[AsyncSession], gateway: ScriptedGateway, remote: Remote, adapter
) -> AgentRunService:
    return AgentRunService(
        factory,
        model_gateway_factory=lambda session: gateway,
        approval_service=ApprovalService(factory, approval_evidence=ApprovalEvidence()),
        action_runtime=ActionRuntime(
            session_factory=factory, mcp_executor=remote.action_executor(factory)
        ),
        checkpoint_adapter=adapter,
        **run_policies(),
    )


@pytest.mark.asyncio
async def test_remote_write_waits_for_approval_then_acts_exactly_once(db_factory, remote) -> None:
    base = await published(db_factory)
    gateway = ScriptedGateway()
    adapter = LangGraphCheckpointAdapter(TEST_DATABASE_URL)
    context = base["context"]

    first = await service(db_factory, gateway, remote, adapter).run(
        context, agent_version_id=base["version"].id, input_text="Refund them"
    )
    assert first.status == "WAITING_APPROVAL"
    # Nothing may have reached the remote before a human said yes.
    assert remote.call_count == 0

    approval = (
        await ApprovalService(db_factory, approval_evidence=ApprovalEvidence()).list(context)
    )[0]
    assert approval.decision_status == ApprovalDecisionStatus.PENDING
    assert approval.tool_identity == TOOL_IDENTITY
    await ApprovalService(db_factory, approval_evidence=ApprovalEvidence()).decide(
        context, approval.id, decision=ApprovalDecisionStatus.APPROVED
    )

    resumed = await service(db_factory, gateway, remote, adapter).resume(
        context, run_id=first.run_id, approval_id=approval.id
    )
    assert resumed.run_id == first.run_id
    assert resumed.status == "SUCCEEDED"
    assert remote.call_count == 1
    # The frozen input schema is a closed object: nothing was added to it on
    # the way out, least of all AgentHub's own identifiers or its idempotency
    # key, which would both break the contract and imply a promise the remote
    # has not made.
    assert remote.seen_arguments == [dict(ARGUMENTS)]

    async with db_factory() as session:
        run = await session.scalar(select(AgentRun).where(AgentRun.id == first.run_id))
        persisted = await session.get(type(approval), approval.id)
    assert run is not None and run.status == "SUCCEEDED"
    assert persisted is not None
    assert persisted.execution_status == ApprovalExecutionStatus.SUCCEEDED


@pytest.mark.asyncio
async def test_denied_remote_write_never_reaches_the_remote(db_factory, remote) -> None:
    base = await published(db_factory)
    gateway = ScriptedGateway()
    adapter = LangGraphCheckpointAdapter(TEST_DATABASE_URL)
    context = base["context"]

    first = await service(db_factory, gateway, remote, adapter).run(
        context, agent_version_id=base["version"].id, input_text="Refund them"
    )
    assert first.status == "WAITING_APPROVAL"

    approval = (
        await ApprovalService(db_factory, approval_evidence=ApprovalEvidence()).list(context)
    )[0]
    decided = await ApprovalService(db_factory, approval_evidence=ApprovalEvidence()).decide(
        context, approval.id, decision=ApprovalDecisionStatus.DENIED
    )
    assert decided.decision_status == ApprovalDecisionStatus.DENIED

    await service(db_factory, gateway, remote, adapter).resume(
        context, run_id=first.run_id, approval_id=approval.id
    )
    assert remote.call_count == 0

    async with db_factory() as session:
        persisted = await session.get(type(approval), approval.id)
    assert persisted is not None
    assert persisted.execution_status != ApprovalExecutionStatus.SUCCEEDED


@pytest.mark.asyncio
async def test_lost_answer_is_unknown_and_resuming_never_calls_twice(db_factory, remote) -> None:
    """The blocker case: the remote acted, we never heard, and we must not re-ask."""

    base = await published(db_factory)
    remote.lose_answer = True
    gateway = ScriptedGateway()
    adapter = LangGraphCheckpointAdapter(TEST_DATABASE_URL)
    context = base["context"]

    first = await service(db_factory, gateway, remote, adapter).run(
        context, agent_version_id=base["version"].id, input_text="Refund them"
    )
    assert first.status == "WAITING_APPROVAL"
    approval = (
        await ApprovalService(db_factory, approval_evidence=ApprovalEvidence()).list(context)
    )[0]
    await ApprovalService(db_factory, approval_evidence=ApprovalEvidence()).decide(
        context, approval.id, decision=ApprovalDecisionStatus.APPROVED
    )

    resumed = await service(db_factory, gateway, remote, adapter).resume(
        context, run_id=first.run_id, approval_id=approval.id
    )
    assert resumed.status == "NEEDS_ATTENTION"
    assert resumed.failure_code == "ACTION_RECONCILIATION_REQUIRED"
    assert remote.call_count == 1

    # Resuming again must read the recorded doubt, not re-run the refund. A
    # second call here would be a second refund with one approval behind it.
    again = await service(db_factory, gateway, remote, adapter).resume(
        context, run_id=first.run_id, approval_id=approval.id
    )
    assert again.status == "NEEDS_ATTENTION"
    assert remote.call_count == 1

    async with db_factory() as session:
        run = await session.scalar(select(AgentRun).where(AgentRun.id == first.run_id))
        persisted = await session.get(type(approval), approval.id)
    assert run is not None and run.status == "NEEDS_ATTENTION"
    assert run.failure_code == "ACTION_RECONCILIATION_REQUIRED"
    assert persisted is not None
    assert persisted.execution_status == ApprovalExecutionStatus.UNKNOWN_OUTCOME


@pytest.mark.asyncio
async def test_cancellation_after_dispatch_is_unknown_and_never_calls_twice(
    db_factory, remote
) -> None:
    """A cancelled task is not evidence the remote did nothing.

    Cancellation arrives as a BaseException, so it is the one failure that can
    slip past ordinary error handling and be read as "nothing happened". Once
    the request has been handed over it must be classified exactly like a lost
    reply: never an ordinary FAILED, and never grounds for asking again.
    """

    base = await published(db_factory)
    remote.cancel_after_dispatch = True
    gateway = ScriptedGateway()
    adapter = LangGraphCheckpointAdapter(TEST_DATABASE_URL)
    context = base["context"]

    first = await service(db_factory, gateway, remote, adapter).run(
        context, agent_version_id=base["version"].id, input_text="Refund them"
    )
    assert first.status == "WAITING_APPROVAL"
    approval = (
        await ApprovalService(db_factory, approval_evidence=ApprovalEvidence()).list(context)
    )[0]
    await ApprovalService(db_factory, approval_evidence=ApprovalEvidence()).decide(
        context, approval.id, decision=ApprovalDecisionStatus.APPROVED
    )

    resumed = await service(db_factory, gateway, remote, adapter).resume(
        context, run_id=first.run_id, approval_id=approval.id
    )
    assert resumed.status == "NEEDS_ATTENTION"
    assert resumed.failure_code == "ACTION_RECONCILIATION_REQUIRED"
    assert remote.call_count == 1

    again = await service(db_factory, gateway, remote, adapter).resume(
        context, run_id=first.run_id, approval_id=approval.id
    )
    assert again.status == "NEEDS_ATTENTION"
    assert remote.call_count == 1

    async with db_factory() as session:
        run = await session.scalar(select(AgentRun).where(AgentRun.id == first.run_id))
        persisted = await session.get(type(approval), approval.id)
    assert run is not None and run.status == "NEEDS_ATTENTION"
    assert run.failure_code == "ACTION_RECONCILIATION_REQUIRED"
    assert persisted is not None
    assert persisted.execution_status == ApprovalExecutionStatus.UNKNOWN_OUTCOME
    assert persisted.execution_status != ApprovalExecutionStatus.FAILED


@pytest.mark.asyncio
async def test_cancellation_before_dispatch_stays_a_cancellation(db_factory) -> None:
    """Nothing was handed over, so the cancellation belongs to whoever asked."""

    del db_factory
    cancelled = anyio.get_cancelled_exc_class()

    @asynccontextmanager
    async def never_reaches_the_wire(_target, _secret, _observation):
        raise cancelled()
        yield  # pragma: no cover - unreachable, keeps this a generator

    adapter = McpClientAdapter(settings=settings(), client_factory=never_reaches_the_wire)
    target = McpConnectionTarget(
        connection_id=uuid4(), endpoint_url=ENDPOINT, auth_type=McpAuthType.NONE
    )

    with pytest.raises(cancelled):
        await adapter.call_tool(
            target,
            None,
            tool_name=REMOTE_TOOL,
            arguments=ARGUMENTS,
            timeout_seconds=5,
            max_result_bytes=65536,
        )


@pytest.mark.asyncio
async def test_disabled_connection_fails_definitely_without_dispatching(db_factory, remote) -> None:
    """Refused before the transport: a definite no, not a maybe."""

    base = await published(db_factory, enabled=False)
    gateway = ScriptedGateway()
    adapter = LangGraphCheckpointAdapter(TEST_DATABASE_URL)
    context = base["context"]

    first = await service(db_factory, gateway, remote, adapter).run(
        context, agent_version_id=base["version"].id, input_text="Refund them"
    )
    assert first.status == "WAITING_APPROVAL"
    approval = (
        await ApprovalService(db_factory, approval_evidence=ApprovalEvidence()).list(context)
    )[0]
    await ApprovalService(db_factory, approval_evidence=ApprovalEvidence()).decide(
        context, approval.id, decision=ApprovalDecisionStatus.APPROVED
    )

    resumed = await service(db_factory, gateway, remote, adapter).resume(
        context, run_id=first.run_id, approval_id=approval.id
    )
    assert resumed.status != "NEEDS_ATTENTION"
    assert remote.call_count == 0

    async with db_factory() as session:
        persisted = await session.get(type(approval), approval.id)
    assert persisted is not None
    assert persisted.execution_status == ApprovalExecutionStatus.FAILED
    assert persisted.failure_code == "MCP_CONNECTION_DISABLED"


@pytest.mark.asyncio
async def test_builtin_write_is_unchanged_when_a_remote_executor_is_present(
    db_factory, remote
) -> None:
    """Adding remote dispatch must not disturb the action that was already here."""

    tool_spec = {
        "kind": "builtin",
        "identity": "create_ticket",
        "description": "Create an internal support ticket.",
        "input_schema": {
            "type": "object",
            "properties": {
                "customer_ref": {"type": "string"},
                "subject": {"type": "string"},
                "priority": {"type": "string", "enum": ["LOW", "MEDIUM", "HIGH"]},
            },
            "required": ["customer_ref", "subject"],
            "additionalProperties": False,
        },
        "effect": "WRITE",
        "risk_level": "HIGH",
        "approval_policy": "ALWAYS",
        "timeout_seconds": 30,
    }
    async with db_factory() as session:
        base = await _seed(session, label=uuid4().hex, tool_spec=tool_spec)
        session.add(
            Customer(workspace_id=base["workspace_id"], customer_ref="cust-1", name="Customer One")
        )
        await session.commit()
    context = base["context"].model_copy(
        update={
            "permissions": frozenset({"agent_run", "tool_run", "workspace_read", "approve_action"})
        }
    )

    class TicketGateway(ScriptedGateway):
        def __init__(self) -> None:
            super().__init__()
            self.responses[0] = ModelResponse(
                content="",
                provider="fake",
                model="frozen-model-a",
                tool_calls=(
                    ModelToolCall(
                        name="create_ticket",
                        arguments={"customer_ref": "cust-1", "subject": "Payment issue"},
                        provider_tool_call_id="call-1",
                    ),
                ),
            )

    gateway = TicketGateway()
    adapter = LangGraphCheckpointAdapter(TEST_DATABASE_URL)

    first = await service(db_factory, gateway, remote, adapter).run(
        context, agent_version_id=base["version"].id, input_text="Open ticket"
    )
    assert first.status == "WAITING_APPROVAL"
    approval = (
        await ApprovalService(db_factory, approval_evidence=ApprovalEvidence()).list(context)
    )[0]
    await ApprovalService(db_factory, approval_evidence=ApprovalEvidence()).decide(
        context, approval.id, decision=ApprovalDecisionStatus.APPROVED
    )
    resumed = await service(db_factory, gateway, remote, adapter).resume(
        context, run_id=first.run_id, approval_id=approval.id
    )
    assert resumed.status == "SUCCEEDED"
    # The remote executor was registered and simply never consulted, because
    # dispatch follows where the tool's body lives, not what is available.
    assert remote.call_count == 0

    async with db_factory() as session:
        tickets = list(
            await session.scalars(select(Ticket).where(Ticket.workspace_id == base["workspace_id"]))
        )
    assert len(tickets) == 1


@pytest.mark.asyncio
async def test_approval_inbox_listing_filters_and_paginates(db_factory, remote) -> None:
    """The paged inbox narrows by decision tab, counts every filtered row."""

    gateway = ScriptedGateway()
    adapter = LangGraphCheckpointAdapter(TEST_DATABASE_URL)
    base = await published(db_factory)
    context = base["context"]
    approvals = ApprovalService(db_factory, approval_evidence=ApprovalEvidence())

    first = await service(db_factory, gateway, remote, adapter).run(
        context, agent_version_id=base["version"].id, input_text="Refund them"
    )
    approval = (await approvals.list(context))[0]
    assert first.status == "WAITING_APPROVAL"

    pending_items, pending_total = await approvals.list_page(context, "PENDING", 50, 0)
    assert pending_total == 1
    assert [item.id for item in pending_items] == [approval.id]

    everything, everything_total = await approvals.list_page(context, None, 50, 0)
    assert everything_total == 1 and len(everything) == 1

    beyond_items, beyond_total = await approvals.list_page(context, "PENDING", 50, 1)
    assert beyond_items == [] and beyond_total == 1

    await approvals.decide(context, approval.id, decision=ApprovalDecisionStatus.APPROVED)
    pending_after, pending_after_total = await approvals.list_page(context, "PENDING", 50, 0)
    assert pending_after == [] and pending_after_total == 0
    decided, decided_total = await approvals.list_page(context, "DECIDED", 50, 0)
    assert decided_total == 1 and [item.id for item in decided] == [approval.id]


@pytest.mark.asyncio
async def test_denial_reason_is_recorded_in_the_audit_log(db_factory, remote) -> None:
    """A denial with a reason lands verbatim in the decision's audit entry."""

    gateway = ScriptedGateway()
    adapter = LangGraphCheckpointAdapter(TEST_DATABASE_URL)
    base = await published(db_factory)
    context = base["context"]

    await service(db_factory, gateway, remote, adapter).run(
        context, agent_version_id=base["version"].id, input_text="Refund them"
    )
    approval = (
        await ApprovalService(db_factory, approval_evidence=ApprovalEvidence()).list(context)
    )[0]
    await ApprovalService(db_factory, approval_evidence=ApprovalEvidence()).decide(
        context,
        approval.id,
        decision=ApprovalDecisionStatus.DENIED,
        reason="金额超出季度退款上限，先走人工复核",
    )

    async with db_factory() as session:
        entry = await session.scalar(
            select(AuditLog).where(
                AuditLog.workspace_id == base["workspace_id"],
                AuditLog.action == "approval.decide",
                AuditLog.resource_id == str(approval.id),
            )
        )
    assert entry is not None
    assert entry.safe_metadata["decision"] == "DENIED"
    assert entry.safe_metadata["reason"] == "金额超出季度退款上限，先走人工复核"
