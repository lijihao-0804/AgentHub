"""Synthetic publication policy and PostgreSQL SQL-shape checks. No database server."""

from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from sqlalchemy.dialects import postgresql

from packages.agent_runtime import publish, release
from packages.agent_runtime.publish import AgentPublishService
from packages.agent_runtime.release import AgentReleaseService
from packages.core.config.settings import Settings
from packages.core.errors.exceptions import AgentHubError
from packages.core.execution_context.models import (
    OrganizationContext,
    PrincipalContext,
    WorkspaceExecutionContext,
)
from packages.model_gateway.models import ModelProfile, ProviderCredential
from tests.unit.test_agent_publish import _agent, _profile

pytestmark = pytest.mark.asyncio


def _context(*permissions):
    return WorkspaceExecutionContext(
        workspace_id=str(uuid4()),
        permissions=frozenset(permissions),
        organization=OrganizationContext(
            principal=PrincipalContext(user_id=str(uuid4()), request_id="team15", trace_id="test"),
            organization_id=str(uuid4()),
            org_role="MEMBER",
        ),
    )


@pytest.fixture
def publisher():
    return AgentPublishService(settings=Settings(_env_file=None, testing=True, environment="test"))


@pytest.mark.parametrize("method", ["list_drafts", "get_draft", "list_versions"])
async def test_draft_and_version_reads_require_workspace_read(publisher, method):
    session = AsyncMock()
    args = [] if method == "list_drafts" else [uuid4()]
    with pytest.raises(AgentHubError) as exc:
        await getattr(publisher, method)(session, _context("agent_edit"), *args)
    assert exc.value.code == "FORBIDDEN"
    assert not session.mock_calls
    session.scalars.return_value = []
    session.scalar.return_value = _agent()
    await getattr(publisher, method)(session, _context("workspace_read"), *args)
    assert session.mock_calls


@pytest.mark.parametrize(
    "runtime",
    [
        {"subagents": {"enabled": True}},
        {"research_subagents": {"enabled": True}},
        {"memory": {"thread_history_search": True}},
    ],
)
@pytest.mark.parametrize("missing", ["primary", "fallback"])
async def test_implicit_tools_require_capable_primary_and_fallback(
    publisher, monkeypatch, runtime, missing
):
    context = _context("agent_edit")
    agent = _agent(workspace_id=UUID(context.workspace_id), runtime_config=runtime)
    fallback_id, credential_id = uuid4(), uuid4()

    async def profile(self, supplied, profile_id):
        assert supplied is context
        primary = profile_id == agent.model_profile_id
        return ModelProfile(
            id=profile_id,
            workspace_id=agent.workspace_id,
            model="example",
            temperature=0,
            max_tokens=128,
            timeout_seconds=5,
            enabled=True,
            capabilities={"tool_calling": missing != ("primary" if primary else "fallback")},
            fallback_profile_id=fallback_id if primary else None,
            provider_credential_id=credential_id,
        )

    monkeypatch.setattr(publish.SqlAlchemyModelGatewayRepository, "get_model_profile", profile)
    session = SimpleNamespace(scalars=AsyncMock(return_value=[]))
    with pytest.raises(AgentHubError) as exc:
        await publisher._resolve_model(session, context, agent)
    assert exc.value.code == "MODEL_CAPABILITY_MISMATCH"

    # Text-only profiles remain valid when these tools are off.
    agent.runtime_config = {"memory": {"thread_history_search": False, "long_term_memory": True}}
    monkeypatch.setattr(
        publish.SqlAlchemyModelGatewayRepository,
        "get_provider_credential",
        AsyncMock(
            return_value=ProviderCredential(
                id=credential_id, workspace_id=agent.workspace_id, provider="deepseek", enabled=True
            )
        ),
    )
    chain, _, _ = await publisher._resolve_model(session, context, agent)
    assert [item.id for item in chain] == [agent.model_profile_id, fallback_id]


@pytest.mark.parametrize("mode", ["LATEST", "PINNED"])
async def test_preview_preserves_permissions_and_only_publish_locks_wiki(
    publisher, monkeypatch, mode
):
    context = _context("agent_edit", "knowledge_run")
    agent = _agent(workspace_id=UUID(context.workspace_id))
    profile = _profile(profile_id=agent.model_profile_id, workspace_id=agent.workspace_id)
    compilation = SimpleNamespace(id=uuid4(), status="PUBLISHED", content_hash="a" * 64)
    binding = SimpleNamespace(
        binding_mode=mode,
        knowledge_base_id=uuid4(),
        wiki_publication_id=compilation.id,
        publication_hash=compilation.content_hash,
    )
    session = AsyncMock()
    session.scalar.return_value = binding
    sources = AsyncMock(return_value=[])
    monkeypatch.setattr(publish.WikiService, "sources", sources)
    with pytest.raises(AgentHubError) as exc:
        await publisher._resolve_wiki_binding(
            session, context.model_copy(update={"permissions": frozenset({"agent_edit"})}), agent
        )
    assert exc.value.code == "FORBIDDEN"
    sources.assert_not_awaited()
    assert session.scalar.await_count == 1
    session.scalar.return_value = None
    assert await publisher._resolve_wiki_binding(session, _context("agent_edit"), agent) is None
    publisher._resolve_model = AsyncMock(return_value=((profile,), {profile.id: "deepseek"}))
    publisher._resolve_knowledge = AsyncMock(return_value=())
    publisher._resolve_tools = AsyncMock(return_value=())
    session.scalar.side_effect = [agent, binding] + ([compilation] if mode == "PINNED" else [])
    session.scalars.return_value = [compilation]
    preview = await publisher.preflight(session, context, agent.id)
    assert preview["status"] == "READY"
    assert sources.await_count == (2 if mode == "LATEST" else 1)
    for call in sources.await_args_list:
        assert call.args[1] is context
        assert not call.kwargs.get("share_lock", False)
    sources.reset_mock()
    session.scalar.side_effect = [agent, binding] + ([compilation] if mode == "PINNED" else [])
    with pytest.raises(AgentHubError) as exc:
        await publisher.publish(session, context, agent.id, expected_resolved_spec_hash="stale")
    assert exc.value.code == "AGENT_PREFLIGHT_STALE"
    assert sources.await_args.args[1] is context
    assert sources.await_args.kwargs["share_lock"] is True
    session.commit.assert_not_awaited()


@pytest.mark.parametrize("missing", [None, "connection", "revision"])
async def test_release_locks_all_connections_before_tool_parents(monkeypatch, missing):
    context = _context("manage_release")
    version = SimpleNamespace(workspace_id=UUID(context.workspace_id), id=uuid4())
    spec = SimpleNamespace(model_plan=SimpleNamespace(chain=()))
    first, second = uuid4(), uuid4()
    tools = tuple(
        SimpleNamespace(revision_id=uuid4(), mcp_connection_id=connection)
        for connection in [second, None, first, second]
    )
    monkeypatch.setattr(
        release.PublishedToolResolver, "list_definitions", AsyncMock(return_value=tools)
    )
    for name in ("_resolve_effective_snapshots", "_resolve_effective_wiki_publications"):
        monkeypatch.setattr(release.AgentRunService, name, AsyncMock())
    statements = []

    async def scalars(statement):
        sql = " ".join(str(statement.compile(dialect=postgresql.dialect())).split())
        statements.append(sql)
        if len(statements) == 1:
            assert "ORDER BY mcp_connections.id FOR SHARE" in sql
            assert "mcp_connections.enabled IS true" in sql
            assert "mcp_connections.secret_ciphertext IS NOT NULL" in sql
            return [first] if missing == "connection" else [first, second]
        assert "ORDER BY tools.id, tool_revisions.id FOR SHARE OF tools" in sql
        assert "tools.enabled IS true" in sql
        return [t.revision_id for t in (tools[:-1] if missing == "revision" else tools)]

    session = SimpleNamespace(scalars=scalars)
    if missing:
        with pytest.raises(AgentHubError) as exc:
            await AgentReleaseService._check_dependencies(session, context, version, spec)
        assert exc.value.code == "AGENT_RELEASE_DEPENDENCY_UNAVAILABLE"
    else:
        await AgentReleaseService._check_dependencies(session, context, version, spec)
    assert len(statements) == (1 if missing == "connection" else 2)
