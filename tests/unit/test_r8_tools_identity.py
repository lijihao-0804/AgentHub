"""A local MCP alias is not evidence of built-in access."""

from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import UUID, uuid4

import pytest

from packages.agent_runtime.publish import AgentPublishService
from packages.core.canonical.json_hash import canonical_json_hash
from packages.core.errors.exceptions import AgentHubError
from packages.evaluation import tool_adapter
from packages.evaluation.policy.binding import _CaseLink
from packages.evaluation.tool_adapter import ToolPolicy
from packages.tools.audit import SqlAlchemyToolAuditSink
from packages.tools.contracts import ToolSourceKind
from packages.tools.registry import ToolRegistry
from packages.tools.runtime import PublishedToolResolver, ToolRuntime
from tests.unit.test_b1_thread_history_search import _agent
from tests.unit.test_published_tool_resolver import _Session, _version
from tests.unit.test_t4_thread_history_binding import revision

pytestmark = pytest.mark.asyncio

# The canonical revision must survive even when its last group is numeric.
REVISION_ID = UUID("abeaceda-bcde-4abc-8abc-123456789012")


@pytest.mark.parametrize("name", ["search_knowledge", "query_wiki"])
@pytest.mark.parametrize("kind", ["builtin", "mcp"])
async def test_published_source_controls_handler_audit_and_knowledge_facts(
    monkeypatch, caplog, name, kind
):
    agent = _agent()
    row = revision(kind)
    row.id = REVISION_ID
    row.spec["identity"] = name
    row.spec_hash = canonical_json_hash(row.spec)
    publish = AsyncMock()
    publish.scalars.return_value = [SimpleNamespace(tool_id=uuid4(), tool_revision_id=row.id)]
    publish.scalar.side_effect = [SimpleNamespace(enabled=True), row]
    publish.execute.return_value = Mock()
    publish.execute.return_value.first.return_value = SimpleNamespace(enabled=True)
    wiki = kind == "builtin" and name == "query_wiki"
    entries = await AgentPublishService()._resolve_tools(publish, None, agent, wiki_bound=wiki)
    assert publish.execute.await_count == int(kind == "mcp")
    version = _version(agent.workspace_id, uuid4(), list(entries), "")
    version.resolved_spec_hash = canonical_json_hash(version.resolved_spec)
    session = _Session(version, [row])
    session.commit = AsyncMock()
    session.add = Mock()

    @asynccontextmanager
    async def factory():
        yield session

    remote, builtin = AsyncMock(return_value={}), AsyncMock(return_value={})
    runtime = ToolRuntime(
        tool_policy=ToolPolicy(),
        session_factory=factory,
        registry=ToolRegistry(handler_overrides={name: builtin}),
        mcp_handler=remote,
        audit_sink=SqlAlchemyToolAuditSink(factory),
    )
    # The resolver session only knows AgentVersion and ToolRevision. Supply
    # evaluation rows separately so dispatch and receipt compare real scopes.
    actor, run_id = uuid4(), uuid4()
    link = _CaseLink(uuid4(), uuid4(), uuid4())
    binding = SimpleNamespace(
        id=uuid4(),
        workspace_id=agent.workspace_id,
        agent_run_id=run_id,
        principal_id=actor,
        experiment_run_id=link.experiment_run_id,
        case_result_id=link.case_id,
        policy_version_id=link.policy_version_id,
        policy_hash="frozen",
        origin="EVALUATION",
        environment_instance_id=None,
        lease_fence=1,
    )
    links = AsyncMock(return_value=link)
    monkeypatch.setattr(tool_adapter, "_current_binding", AsyncMock(return_value=binding))
    monkeypatch.setattr(tool_adapter, "linked_experiment", links)
    monkeypatch.setattr(tool_adapter, "server_config_for_definition", AsyncMock(return_value={}))
    permit = SimpleNamespace(decision="ALLOW", reason_code="allowed", permit_id=str(uuid4()))
    monkeypatch.setattr(
        tool_adapter.EvaluationDispatchGuard, "decide", AsyncMock(return_value=permit)
    )
    monkeypatch.setattr(tool_adapter, "consume_dispatch_permit", AsyncMock())
    records = AsyncMock()
    monkeypatch.setattr(tool_adapter.EvidenceService, "record_fact", records)
    fact = AsyncMock()
    monkeypatch.setattr("packages.evaluation.evidence.collector.record_knowledge_fact", fact)
    result = await runtime.execute(
        context=SimpleNamespace(
            workspace_id=str(agent.workspace_id),
            organization=SimpleNamespace(organization_id=str(uuid4())),
            permissions={"tool_run"},
            execution_origin="EVALUATION",
            user_id=str(actor),
            request_id="r8",
        ),
        agent_version_id=version.id,
        tool_identity=name,
        arguments={"query": "q"},
        tool_call_id="call",
        evaluation_agent_run_id=run_id,
    )
    assert result.status.value == "SUCCESS"
    assert remote.await_count == int(kind == "mcp")
    assert builtin.await_count == fact.await_count == int(kind == "builtin")
    assert "tool_result_evidence_record_failed" not in caplog.text
    assert links.await_count == 2
    assert [call.kwargs["kind"] for call in records.await_args_list] == [
        "TOOL_DISPATCH",
        "TOOL_RESULT",
    ]
    assert all(call.kwargs["case_result_id"] == link.case_id for call in records.await_args_list)
    if kind == "builtin":
        fact.assert_awaited_once_with(
            session,
            workspace_id=agent.workspace_id,
            agent_run_id=run_id,
            tool_identity=name,
            result_count=0,
        )
    definition = (remote if kind == "mcp" else builtin).await_args.args[1]
    assert (
        definition.revision_id == row.id and definition.source_kind is ToolSourceKind[kind.upper()]
    )
    session.add.assert_called_once()
    event = session.add.call_args.args[0]
    assert event.action == ("wiki_query" if wiki else "tool.execute")
    assert event.safe_metadata["source_kind"] == kind.upper()
    assert event.safe_metadata["tool_revision_id"] == str(row.id)
    assert event.safe_metadata["argument_keys"] == ["query"]
    assert "query" not in event.safe_metadata


@pytest.mark.parametrize("name", ["search_thread_history", "query_wiki"])
async def test_legacy_history_alias_and_unknown_wiki_do_not_audit_builtin_access(name):
    row = revision("mcp")
    row.id = REVISION_ID
    entry = {"tool_revision_id": str(row.id), "tool_spec_hash": row.spec_hash}
    version = _version(uuid4(), uuid4(), [entry], "")
    version.resolved_spec_hash = canonical_json_hash(version.resolved_spec)
    session = _Session(version, [row])
    session.add, session.commit = Mock(), AsyncMock()

    @asynccontextmanager
    async def factory():
        yield session

    remote = AsyncMock(return_value={})
    runtime = ToolRuntime(
        session_factory=factory, mcp_handler=remote, audit_sink=SqlAlchemyToolAuditSink(factory)
    )
    result = await runtime.execute(
        context=SimpleNamespace(
            workspace_id=str(version.workspace_id),
            organization=SimpleNamespace(organization_id=str(uuid4())),
            permissions={"tool_run"},
            user_id=str(uuid4()),
            request_id="r8",
        ),
        agent_version_id=version.id,
        tool_identity=name,
        arguments={"query": "q"},
        tool_call_id="call",
    )
    legacy = name == "search_thread_history"
    assert result.error_code == (None if legacy else "UNKNOWN_TOOL")
    assert remote.await_count == int(legacy)
    session.add.assert_called_once()
    session.commit.assert_awaited_once()
    event = session.add.call_args.args[0]
    assert event.action == "tool.execute"
    assert event.safe_metadata["source_kind"] == ("MCP" if legacy else None)
    assert event.safe_metadata["tool_revision_id"] == (str(row.id) if legacy else None)


async def test_frozen_source_cannot_be_replaced_by_a_projection_label():
    row = revision("builtin")
    row.spec["identity"] = "query_wiki"
    row.spec_hash = canonical_json_hash(row.spec)
    entry = {"tool_revision_id": str(row.id), "tool_spec_hash": row.spec_hash, "source_kind": "mcp"}
    version = _version(uuid4(), uuid4(), [entry], "")
    version.resolved_spec_hash = canonical_json_hash(version.resolved_spec)
    resolver = PublishedToolResolver(_Session(version, [row]))
    params = dict(
        workspace_id=version.workspace_id, agent_version_id=version.id, tool_identity="query_wiki"
    )
    definition = await resolver.resolve(**params)
    assert definition.source_kind is ToolSourceKind.BUILTIN
    assert definition.revision_id == row.id
    entry["tool_spec_hash"] = "0" * 64
    version.resolved_spec_hash = canonical_json_hash(version.resolved_spec)
    with pytest.raises(AgentHubError, match="published tool binding"):
        await resolver.resolve(**params)
