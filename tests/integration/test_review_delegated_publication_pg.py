"""M4/M5: published tools through the whole Run graph, with offline model and MCP."""

from collections import defaultdict
from decimal import Decimal
from unittest.mock import AsyncMock

import pytest
from mcp_types import Tool as RemoteTool
from sqlalchemy import event
from sqlalchemy.orm.attributes import set_committed_value

from apps.literature_mcp.server import GET_PAPER, GET_PAPER_INPUT_SCHEMA
from apps.run_policies import run_policies
from packages.agent_runtime.frozen import parse_frozen_agent_spec
from packages.agent_runtime.models import AgentRun, AgentTool, AgentVersion, Tool, ToolRevision
from packages.agent_runtime.publish import AgentPublishService
from packages.agent_runtime.research_subagents import DELEGATE_RESEARCH_SUBTASKS
from packages.agent_runtime.runtime import AgentRunService
from packages.agent_runtime.subagent_contract import worker_spend
from packages.agent_runtime.tool_revisions import ToolRevisionService
from packages.model_gateway.contracts import CostEstimate, ModelResponse, ModelToolCall, ModelUsage
from packages.model_gateway.credentials import (
    ProviderCredentialCipher,
    encrypt_provider_credential_secret,
)
from packages.model_gateway.gateway import SqlAlchemyModelGateway
from packages.model_gateway.models import ModelProfile, ProviderCredential
from packages.tools.contracts import ToolSourceKind
from packages.tools.registry import ToolRegistry
from packages.tools.runtime import PublishedToolCatalog, PublishedToolResolver, ToolRuntime
from tests.integration.test_enhancement3bc_mcp_import import (
    IMPORT_ARGS,
    Remote,
    create_base,
    create_connection,
)
from tests.integration.test_m5a_approval_runtime import TEST_DATABASE_URL
from tests.integration.test_m5a_approval_runtime import db_factory as db_factory
from tests.integration.test_m5a_approval_runtime import migrated_database as migrated_database
from tests.support.ae6b_database_urls import require_isolated_test_database_url

pytestmark = [
    pytest.mark.integration,
    pytest.mark.asyncio,
    pytest.mark.skipif(not TEST_DATABASE_URL, reason="disposable PostgreSQL required"),
]
if TEST_DATABASE_URL:
    if require_isolated_test_database_url(TEST_DATABASE_URL).host not in {
        "localhost",
        "127.0.0.1",
        "::1",
    }:
        pytest.skip("loopback PostgreSQL only", allow_module_level=True)

SELECTOR = "complementary_v1"
SEARCH = "search_knowledge"
LIMIT = 3
DELEGATE = ModelToolCall(
    DELEGATE_RESEARCH_SUBTASKS,
    {
        "subtasks": [
            {"role": "paper_reader", "objective": "Check the methods of the first study"},
            {"role": "paper_reader", "objective": "Verify the findings in the second study"},
        ]
    },
    "delegate",
)


async def _publish(factory, cipher):
    async with factory() as session:
        base = await create_base(session)
        ctx, workspace = base["context"], base["workspace_id"]
        profile = await session.get(ModelProfile, base["profile_id"])
        credential = await session.get(ProviderCredential, profile.provider_credential_id)
        encrypt_provider_credential_secret(credential, "offline-model", cipher=cipher)
        await session.commit()
        connection = await create_connection(session, ctx)
        remote = Remote(
            [
                RemoteTool(
                    name=GET_PAPER, description="Read a paper", inputSchema=GET_PAPER_INPUT_SCHEMA
                )
            ]
        )
        paper, revision = await remote.service().import_tool(
            session,
            ctx,
            connection,
            **{
                **IMPORT_ARGS,
                "remote_tool_name": GET_PAPER,
                "identity": GET_PAPER,
                "name": "Paper",
            },
        )
        builtin = Tool(workspace_id=workspace, name=SEARCH)
        session.add(builtin)
        await session.flush()
        search = await ToolRevisionService().create_revision(
            session,
            ctx,
            tool_id=builtin.id,
            spec={
                "kind": "builtin",
                "identity": SEARCH,
                "description": "Search knowledge",
                "effect": "READ",
                "risk_level": "LOW",
                "approval_policy": "NEVER",
                "input_schema": {
                    "type": "object",
                    "properties": {"query": {"type": "string"}},
                    "required": ["query"],
                    "additionalProperties": False,
                },
            },
        )
        publisher = AgentPublishService()
        agent = await publisher.create_draft(
            session,
            ctx,
            name="Paper review",
            system_prompt="Compare papers.",
            model_profile_id=base["profile_id"],
            retrieval_config={
                "evidence_set_selector": SELECTOR,
                "final_top_k": 2,
                "context_budget_bytes": 8000,
            },
            runtime_config={
                "research_subagents": {"enabled": True},
                "max_tool_calls": LIMIT,
                "max_parallel_reads": 1,
                "memory": {"long_term_memory": False},
            },
        )
        for tool, rev in ((paper, revision), (builtin, search)):
            session.add(
                AgentTool(
                    workspace_id=workspace,
                    agent_id=agent.id,
                    tool_id=tool.id,
                    tool_revision_id=rev.id,
                )
            )
        await session.commit()
        published = await publisher.publish(session, ctx, agent.id)
    async with factory() as session:
        version = await session.get(AgentVersion, published.id)
        spec = parse_frozen_agent_spec(version.resolved_spec, workspace_id=workspace)
        assert spec.runtime["research_subagents"]["enabled"]
        assert spec.runtime["max_tool_calls"] == LIMIT
        assert version.resolved_spec["retrieval"]["evidence_set_selector"] == SELECTOR
        definitions = await PublishedToolCatalog(session).list(
            workspace_id=workspace, agent_version_id=published.id
        )
        by_name = {d.identity: d for d in definitions}
        assert by_name[GET_PAPER].source_kind is ToolSourceKind.MCP
        assert by_name[GET_PAPER].revision_id == revision.id
        assert "evidence_set_selector" not in by_name[GET_PAPER].retrieval_config
        assert by_name[SEARCH].source_kind is ToolSourceKind.BUILTIN
        assert by_name[SEARCH].retrieval_config["evidence_set_selector"] == SELECTOR
    return ctx, published, connection, revision.id


def _paper(label, invalid=False):
    return ModelToolCall(GET_PAPER, {"paper_id": 42 if invalid else label}, label)


class Script:
    def __init__(self, scenario, delegated):
        self.scenario = scenario
        self.delegated = delegated
        self.requests = defaultdict(list)

    async def complete(self, profile, credential, request):
        spend = worker_spend.get(None)
        slot = spend.slot if spend else "parent"
        self.requests[slot].append(request)
        turn = len(self.requests[slot])
        calls = ()
        if slot == "parent":
            if turn == 1:
                calls = (
                    (DELEGATE,)
                    if self.delegated and self.scenario != "budget"
                    else (_paper("parent", self.scenario == "invalid"),)
                )
            elif turn == 2 and self.scenario == "budget":
                # Spend one slot in an earlier parent round, then offer four distinct reads.
                calls = (DELEGATE,)
        elif turn == 1:
            if self.scenario == "selector":
                calls = (ModelToolCall(SEARCH, {"query": f"study {slot}"}, f"s{slot}"),)
            else:
                calls = tuple(
                    _paper(f"w{slot}-{n}", self.scenario == "invalid")
                    for n in range(2 if self.scenario == "budget" else 1)
                )
        return ModelResponse(
            content="" if calls else "Review complete.",
            provider=credential.provider,
            model=profile.model,
            tool_calls=calls,
            usage=ModelUsage(10, 2, 12),
            cost_estimate=CostEstimate(Decimal("0.001"), "USD"),
        )

    def observations(self, slot):
        return [m.content for req in self.requests[slot] for m in req.messages if m.role == "tool"]


@pytest.mark.parametrize("scenario", ["paper", "invalid", "selector", "budget", "mismatch"])
async def test_published_parent_and_workers(db_factory, monkeypatch, scenario):
    cipher = ProviderCredentialCipher.from_settings()
    ctx, published, connection, revision = await _publish(db_factory, cipher)
    for delegated in [True] if scenario in {"selector", "budget"} else [False, True]:
        model = Script(scenario, delegated)
        mcp = AsyncMock(return_value={"title": "Synthetic paper"})
        builtin = AsyncMock(return_value={})
        runtime = ToolRuntime(
            session_factory=db_factory,
            mcp_handler=mcp,
            registry=ToolRegistry(handler_overrides={SEARCH: builtin}),
        )
        service = AgentRunService(
            db_factory,
            tool_runtime=runtime,
            model_gateway_factory=lambda session, model=model: SqlAlchemyModelGateway(
                session, adapter=model, credential_cipher=cipher
            ),
            **run_policies(),
        )
        corruptions = []

        def corrupt_loaded_revision(row, _context, model=model, corruptions=corruptions):
            # Simulate a stale revision read after PREPARE. Never update a published row.
            if row.id == revision and model.requests.get("parent"):
                corruptions.append(row.id)
                set_committed_value(row, "spec_hash", "0" * 64)

        with monkeypatch.context() as patch:
            if scenario == "mismatch":
                patch.setattr(PublishedToolResolver, "_cache_get", staticmethod(lambda key: None))
                event.listen(ToolRevision, "load", corrupt_loaded_revision)
            try:
                result = await service.run(
                    ctx, agent_version_id=published.id, input_text="Compare studies."
                )
            finally:
                if scenario == "mismatch":
                    event.remove(ToolRevision, "load", corrupt_loaded_revision)
        async with db_factory() as session:
            run = await session.get(AgentRun, result.run_id)
            assert run.agent_version_id == published.id
            assert run.resolved_spec_hash == published.resolved_spec_hash
        builtin.assert_not_awaited()
        parent = model.requests["parent"]
        assert {GET_PAPER, SEARCH, DELEGATE_RESEARCH_SUBTASKS} <= {t.name for t in parent[0].tools}
        if scenario == "mismatch":
            assert corruptions
            assert result.status == "FAILED"
            assert result.failure_code == run.failure_code == "TOOL_REVISION_INTEGRITY_ERROR"
            assert len(parent) == 1
            assert all(len(turns) == 1 for turns in model.requests.values())
            assert (len(model.requests) > 1) == delegated
            mcp.assert_not_awaited()
            continue
        assert result.status == "SUCCEEDED", result.failure_code
        assert len(parent) == (3 if scenario == "budget" else 2)
        if delegated:
            for slot in (0, 1):
                assert len(model.requests[slot]) == 2
                assert {GET_PAPER, SEARCH} <= {t.name for t in model.requests[slot][0].tools}
        if scenario in {"selector", "invalid"}:
            code = (
                "RESEARCH_SELECTOR_DISABLED" if scenario == "selector" else "TOOL_ARGUMENT_INVALID"
            )
            for slot in (0, 1) if delegated else ("parent",):
                assert any(code in text for text in model.observations(slot))
            mcp.assert_not_awaited()
            if scenario == "selector":
                assert run.physical_read_count == 0
            continue
        labels = []
        for call in mcp.await_args_list:
            execution, definition, arguments, _ = call.args
            assert execution.agent_version_id == published.id
            assert execution.workspace_id == ctx.workspace_id
            assert execution.selector_binding is None
            assert definition.identity == definition.mcp_tool_name == GET_PAPER
            assert definition.mcp_connection_id == connection and definition.revision_id == revision
            assert definition.source_kind is ToolSourceKind.MCP
            assert "evidence_set_selector" not in definition.retrieval_config
            assert set(arguments) == {"paper_id"}
            labels.append(arguments["paper_id"])
        assert run.physical_read_count == len(labels)
        if scenario == "budget":
            assert len(set(labels)) == len(labels) == LIMIT and labels[0] == "parent"
            assert set(labels[1:]) <= {"w0-0", "w0-1", "w1-0", "w1-1"}
            assert (
                sum(
                    "AGENT_MAX_TOOL_CALLS_EXCEEDED" in text
                    for slot in (0, 1)
                    for text in model.observations(slot)
                )
                == 2
            )
        else:
            assert sorted(labels) == (["w0-0", "w1-0"] if delegated else ["parent"])
