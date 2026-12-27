"""One synthetic publication, exercised through the actual offline consumers."""

from copy import deepcopy
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, Mock
from uuid import UUID, uuid4

import pytest
from sqlalchemy.sql.selectable import CompoundSelect

from apps.api.schemas.agents import AgentCreateRequest
from packages.agent_runtime import runtime_service
from packages.agent_runtime.frozen import parse_frozen_agent_spec
from packages.agent_runtime.publish import AgentPublishService, _resolved_spec
from packages.agent_runtime.runtime_graph import _AgentRunGraph
from packages.agent_runtime.runtime_projection import AgentRunExecutionOverrides
from packages.agent_runtime.runtime_service import AgentRunService, with_run_research_profile
from packages.core.canonical.json_hash import canonical_json_hash
from packages.core.errors.exceptions import AgentHubError
from packages.core.execution_context.models import WorkspaceExecutionContext
from packages.core.tool_input_schema import effective_input_schema
from packages.evaluation.experiments import ExperimentService
from packages.evaluation.policy.models import EvaluationRunBinding
from packages.evaluation.run_adapter import RunGovernance
from packages.knowledge.snapshots import KNOWLEDGE_SNAPSHOT_SCHEMA_VERSION, _content_hash
from packages.tools.registry import ToolRegistry
from packages.tools.runtime import ToolRuntime
from tests.unit.test_agent_publish import _agent, _profile, _snapshot, _spec


@pytest.mark.parametrize(
    "section,key,bad",
    [
        ("retrieval", "knowledge_snapshots", []),
        ("retrieval", "knowledge_snapshot_ids", []),
        ("retrieval", "per_hop_complementary", False),
        ("model", "retry_policy", {"max_attempts": True}),
        ("model", "fallback_chain", [str(uuid4())]),
        ("prompt", "prompt_version", True),
    ],
)
def test_conflicting_frozen_fields_fail_closed(section, key, bad):
    agent = _agent()
    raw = _spec(agent)
    raw[section][key] = bad
    with pytest.raises(AgentHubError) as exc:
        parse_frozen_agent_spec(raw, workspace_id=agent.workspace_id)
    assert exc.value.code == "AGENT_VERSION_MODEL_BINDING_INVALID"


@pytest.mark.asyncio
async def test_v1_snapshot_replay_does_not_require_a_knowledge_base_or_lookup():
    agent = _agent()
    raw = _spec(agent)
    refs = raw["retrieval"]["knowledge_snapshots"]
    raw.update(
        spec_schema_version=1,
        retrieval={"knowledge_snapshots": refs},
        prompt={"system": "old prompt", "version": 2},
        runtime={},
    )
    digest = canonical_json_hash(raw)
    frozen = parse_frozen_agent_spec(raw, workspace_id=agent.workspace_id)
    assert (frozen.system_prompt, frozen.prompt_version) == ("old prompt", 2)
    assert frozen.runtime["max_tool_calls"] == 12 and frozen.runtime["max_parallel_reads"] == 3
    assert frozen.knowledge_bindings[0].knowledge_base_id is None
    assert (
        await AgentRunService._resolve_effective_snapshots(
            Mock(spec=[]), context(agent.workspace_id), frozen
        )
        == refs
    )
    version = SimpleNamespace(
        id=uuid4(), version_number=1, resolved_spec=raw, resolved_spec_hash=digest
    )
    publisher = AgentPublishService()
    publisher.get_version = AsyncMock(return_value=version)
    derived = await publisher.derive_draft_values(
        Mock(spec=[]), context(agent.workspace_id), agent.id, version.id
    )
    assert derived["values"]["system_prompt"] == frozen.system_prompt
    assert derived["values"]["prompt_version"] == frozen.prompt_version
    assert canonical_json_hash(raw) == digest


def context(workspace):
    return WorkspaceExecutionContext.model_validate(
        {
            "workspace_id": str(workspace),
            "permissions": ["agent_edit", "tool_run", "knowledge_run"],
            "organization": {
                "organization_id": str(uuid4()),
                "org_role": "MEMBER",
                "principal": {
                    "user_id": str(uuid4()),
                    "request_id": "publish",
                    "trace_id": "offline",
                },
            },
        }
    )


async def publication():
    request = AgentCreateRequest(
        name="Contract",
        system_prompt="Cite evidence.",
        model_profile_id=uuid4(),
        knowledge_binding_mode="LATEST",
        retrieval_config=dict(
            retrieval_strategy="HYBRID_RERANK",
            evidence_set_selector="per_hop_rerank",
            context_budget_bytes=8192,
            candidate_top_k=20,
            final_top_k=2,
            per_hop_complementary=False,
        ),
        runtime_config=dict(
            max_tool_calls=2,
            max_parallel_reads=1,
            context_policy={
                "policy_version": "adaptive_context_v1",
                "workspace_input_limit": 16000,
            },
        ),
    )
    agent = _agent(**request.model_dump(exclude_unset=True))
    ctx = context(agent.workspace_id)
    profile = _profile(profile_id=agent.model_profile_id, workspace_id=agent.workspace_id)
    kb = uuid4()
    wiki = dict(
        schema_version=1,
        knowledge_base_id=str(kb),
        binding_mode="LATEST",
        wiki_publication_id=str(uuid4()),
        publication_hash="a" * 64,
    )
    tool_spec = dict(
        kind="builtin",
        identity="search_knowledge",
        effect="READ",
        risk_level="LOW",
        approval_policy="NEVER",
        input_schema={
            "type": "object",
            "required": ["query"],
            "properties": {"query": {"type": "string", "maxLength": 80}},
        },
    )
    revision = SimpleNamespace(id=uuid4(), spec=tool_spec, spec_hash=canonical_json_hash(tool_spec))
    publisher = AgentPublishService()
    publisher._load_agent = AsyncMock(return_value=agent)
    publisher._resolve_model = AsyncMock(return_value=((profile,), {profile.id: "offline"}))
    publisher._resolve_wiki_binding = AsyncMock(return_value=wiki)
    session = Mock(
        scalars=AsyncMock(
            side_effect=[
                [SimpleNamespace(knowledge_base_id=kb, binding_mode="LATEST")],
                [SimpleNamespace(tool_id=uuid4(), tool_revision_id=revision.id)],
            ]
        ),
        scalar=AsyncMock(side_effect=[SimpleNamespace(enabled=True), revision, None]),
        commit=AsyncMock(),
    )
    session.add.side_effect = lambda row: setattr(row, "id", uuid4())
    published = await publisher.publish(session, ctx, agent.id)
    version = session.add.call_args.args[0]
    assert (
        published.resolved_spec_hash
        == version.resolved_spec_hash
        == canonical_json_hash(version.resolved_spec)
    )
    return ctx, version, revision


def published_run_session(monkeypatch, session, access, version):
    """Supply current membership and SQL rows for an ordinary published Run."""

    async def workspace_access(db, *, principal, workspace_id):
        assert db is session
        assert workspace_id == version.workspace_id == UUID(access.workspace_id)
        assert principal.user_id == access.user_id
        return SimpleNamespace(context=access)

    def scalar(statement):
        if statement.is_update:
            return 1
        if isinstance(statement, CompoundSelect):
            # No evaluation marker on this Run or its PREPARE step.
            return None
        entity = statement.column_descriptions[0]["entity"]
        if entity is runtime_service.User:
            return True
        if entity is EvaluationRunBinding:
            return None
        assert entity is runtime_service.AgentVersion
        return version

    monkeypatch.setattr(
        runtime_service.TenantService, "get_workspace_access", staticmethod(workspace_access)
    )
    session.scalar.side_effect = scalar
    # Case links use all(), tool revisions use scalars().all().
    session.execute.return_value.all.return_value = []


@pytest.mark.asyncio
async def test_published_inputs_survive_experiment_freeze_and_worker_replay(monkeypatch):
    ctx, version, revision = await publication()
    raw = version.resolved_spec
    original = deepcopy(raw)
    frozen = parse_frozen_agent_spec(raw, workspace_id=version.workspace_id)
    (binding,) = frozen.knowledge_bindings
    assert binding.binding_mode == "LATEST" and binding.snapshot_id is None
    assert raw["retrieval"]["knowledge_snapshots"] == []
    assert (
        str(frozen.wiki_binding.wiki_publication_id) == raw["wiki_binding"]["wiki_publication_id"]
    )
    kb = binding.knowledge_base_id
    snapshot = SimpleNamespace(
        workspace_id=version.workspace_id,
        knowledge_base_id=kb,
        id=uuid4(),
        created_at=datetime.now(UTC),
        snapshot_schema_version=KNOWLEDGE_SNAPSHOT_SCHEMA_VERSION,
        content_hash=_content_hash(kb, []),
    )
    freeze = Mock(
        scalar=AsyncMock(side_effect=[kb, snapshot]),
        scalars=AsyncMock(return_value=[]),
        execute=AsyncMock(return_value=[]),
    )
    records = await ExperimentService()._freeze_knowledge(freeze, ctx, version.workspace_id, raw)
    freeze.scalars.assert_awaited_once()
    replay = Mock(spec=["scalar"], scalar=AsyncMock(return_value=snapshot))
    overrides = AgentRunExecutionOverrides.for_evaluation(records)
    rows = Mock()
    rows.scalars.return_value.all.return_value = [revision]
    session = MagicMock(scalar=AsyncMock(), execute=AsyncMock(return_value=rows))
    session.__aenter__.return_value = session
    factory = Mock(return_value=session)
    handler = AsyncMock(return_value={"results": []})
    tools = ToolRuntime(
        session_factory=factory,
        registry=ToolRegistry(handler_overrides={"search_knowledge": handler}),
    )
    runtime = AgentRunService(
        factory, tool_runtime=tools, run_governance=RunGovernance(), summary_request_counter=None
    )
    for _ in range(2):
        refs = await runtime._validate_frozen_execution_snapshots(replay, ctx, frozen, overrides)
        assert refs == [
            dict(
                knowledge_base_id=str(kb),
                snapshot_id=str(snapshot.id),
                snapshot_hash=snapshot.content_hash,
            )
        ]
    assert replay.scalar.await_count == 2

    run = SimpleNamespace(
        id=uuid4(),
        agent_version_id=version.id,
        workspace_id=version.workspace_id,
        created_by=UUID(ctx.user_id),
        is_evaluation=False,
        research_profile="physics",
        thread_id=None,
        input_text="test",
        resolved_spec_hash=version.resolved_spec_hash,
    )
    access = ctx.model_copy(
        update={
            "research_profile": "other",
            "permissions": frozenset({"agent_run", "tool_run", "knowledge_run"}),
        }
    )
    published_run_session(monkeypatch, session, access, version)
    actor = with_run_research_profile(access, run)
    assert (
        actor.permissions == access.permissions and actor.research_profile == run.research_profile
    )
    graph = _AgentRunGraph(runtime, actor, run)
    graph.step = AsyncMock()
    graph._stop_if_requested = AsyncMock(return_value=None)
    state = await graph.prepare({})
    assert state["spec"] == frozen
    catalog = state["tool_definitions"]["search_knowledge"]
    (advertised,) = graph._model_tool_definitions(state["tool_definitions"])
    assert advertised.name == catalog.identity == revision.spec["identity"]
    assert advertised.parameters == effective_input_schema(revision.spec["input_schema"])

    state.update(
        effective_knowledge_snapshots=refs,
        effective_wiki_publications=[raw["wiki_binding"]],
        pending_tool_calls=[
            dict(name=catalog.identity, arguments={"query": "test"}, tool_call_id=str(i))
            for i in range(3)
        ],
    )
    outcome = await graph.read_execute(state)
    assert outcome["executed_observations"]["2"].error_code == "AGENT_MAX_TOOL_CALLS_EXCEEDED"
    assert handler.await_count == outcome["physical_read_count"] == 2
    for call in handler.await_args_list:
        execution, tool, arguments, _ = call.args
        assert execution.workspace_context == actor
        assert execution.selector_binding[2]["workspace_input_limit"] == 16000
        assert arguments == {"query": "test"}
        assert tool.input_schema == advertised.parameters
        assert tool.revision_id == catalog.revision_id == revision.id
        assert tool.spec_hash == catalog.spec_hash == revision.spec_hash
        assert tool.retrieval_config["per_hop_complementary"] is False
        assert tool.snapshot_refs == (
            {"snapshot_id": str(snapshot.id), "snapshot_hash": snapshot.content_hash},
        )
        assert tool.wiki_binding["publication_hash"] == frozen.wiki_binding.publication_hash

    request = dict(
        agent_version_id=version.id, tool_identity=catalog.identity, tool_call_id="denied"
    )
    invalid = await tools.execute(**request, context=actor, arguments={"query": "x" * 81})
    assert invalid.error_code == "TOOL_ARGUMENT_INVALID"
    revoked = with_run_research_profile(access.model_copy(update={"permissions": frozenset()}), run)
    with pytest.raises(AgentHubError) as exc:
        await tools.execute(**request, context=revoked, arguments={"query": "test"})
    assert exc.value.code == "FORBIDDEN"
    assert handler.await_count == 2
    assert raw == original and canonical_json_hash(raw) == version.resolved_spec_hash


# Canonical digests from 363dcffb. V5 uses the projection only, never the
# publication endpoint, which still enforces the summary quality gate.
@pytest.mark.parametrize(
    "schema,digest",
    [
        (2, "b14da5bd10f695299c869b5e263e006c7592dbe27c74b785c62845bf352aa45e"),
        (3, "b2c96c33b180cdca0559239ad016067dd3953e61f92a4c7e4587ad285fd4ddd4"),
        (4, "87aafefb2527a8166491d2f134b0e5b4b5bada392157d4750860b76a40313e74"),
        (5, "131ae6b66af0cda303e20e3fadcf00a52842e57f350b9ba40a8d0be30c838278"),
    ],
)
def test_existing_canonical_hashes(schema, digest):
    runtime = {}
    if schema >= 3:
        runtime["context_policy"] = {"policy_version": "adaptive_context_v1"}
    if schema >= 4:
        runtime["history_policy"] = "deterministic_history_v1"
    if schema == 5:
        runtime["summary_policy"] = {"enabled": True}
    agent = _agent(workspace_id=UUID(int=12), model_profile_id=UUID(int=13), runtime_config=runtime)
    profile = _profile(profile_id=agent.model_profile_id, workspace_id=agent.workspace_id)
    deployment = SimpleNamespace(
        knowledge_embedding_model="BAAI/bge-m3",
        knowledge_reranker_model="BAAI/bge-reranker-v2-m3",
        knowledge_sparse_mode="log_tf",
    )
    raw = _resolved_spec(
        agent=agent,
        settings=deployment,
        model=((profile,), {profile.id: "offline"}),
        tools=(),
        snapshots=(_snapshot(),),
    )
    assert raw["spec_schema_version"] == schema
    assert canonical_json_hash(raw) == digest
    frozen = parse_frozen_agent_spec(raw, workspace_id=agent.workspace_id)
    assert frozen.knowledge_bindings[0].snapshot_hash == _snapshot().content_hash
    assert canonical_json_hash(raw) == digest
