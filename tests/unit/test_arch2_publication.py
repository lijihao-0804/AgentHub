"""D04 / A03 publication boundaries, including the M4-C v1 wire shape."""

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, Mock
from uuid import UUID, uuid4

import pytest
from langgraph.checkpoint.serde.jsonplus import JsonPlusSerializer

from packages.agent_runtime.adapters.langgraph.checkpoint import _CHECKPOINT_MSGPACK_ALLOWLIST
from packages.agent_runtime.frozen import FrozenMemoryExtractor, parse_frozen_agent_spec
from packages.agent_runtime.runtime_graph import _AgentRunGraph
from packages.agent_runtime.runtime_projection import AgentRunExecutionOverrides
from packages.agent_runtime.runtime_service import AgentRunService
from packages.core.canonical.json_hash import canonical_json_hash
from packages.core.errors.exceptions import AgentHubError
from packages.evaluation.experiments import ExperimentService
from packages.knowledge.snapshots import _content_hash
from packages.tools.registry import ToolRegistry
from tests.unit.test_agent_publish import _agent, _spec
from tests.unit.test_arch_frozen_contract import context, publication, published_run_session
from tests.unit.test_arch_run_composition import ordinary as ordinary
from tests.unit.test_mem08_extractor import snapshot


@pytest.mark.asyncio
async def test_checkpoint_restores_published_extractor():
    version = await snapshot()
    spec = parse_frozen_agent_spec(version.resolved_spec, workspace_id=version.workspace_id)
    serde = JsonPlusSerializer(allowed_msgpack_modules=_CHECKPOINT_MSGPACK_ALLOWLIST)
    restored = serde.loads_typed(serde.dumps_typed(spec))
    assert isinstance(restored.memory_extractor, FrozenMemoryExtractor)
    assert restored.memory_extractor.model_plan.primary == spec.memory_extractor.model_plan.primary
    assert restored.memory_extractor.runtime == spec.memory_extractor.runtime


def test_v1_rejects_disagreement_between_snapshot_ids_and_refs():
    agent = _agent()
    raw = _spec(agent)
    raw["spec_schema_version"] = 1
    del raw["retrieval"]["knowledge_bindings"]
    raw["retrieval"]["knowledge_snapshot_ids"] = [str(uuid4())]
    with pytest.raises(AgentHubError) as exc:
        parse_frozen_agent_spec(raw, workspace_id=agent.workspace_id)
    assert exc.value.code == "AGENT_VERSION_MODEL_BINDING_INVALID"


@pytest.mark.asyncio
@pytest.mark.parametrize("bad_version", [True, 1.0])
async def test_wiki_schema_requires_integer_version(bad_version):
    _, version, _ = await publication()
    version.resolved_spec["wiki_binding"]["schema_version"] = bad_version
    with pytest.raises(AgentHubError) as exc:
        parse_frozen_agent_spec(version.resolved_spec, workspace_id=version.workspace_id)
    assert exc.value.code == "AGENT_VERSION_MODEL_BINDING_INVALID"


@pytest.mark.asyncio
async def test_v1_pinned_search_through_preparation_and_dispatch(ordinary, monkeypatch):
    ctx, version, revision = await publication()
    raw = _spec(_agent(workspace_id=version.workspace_id))
    raw["tools"] = version.resolved_spec["tools"]
    raw["spec_schema_version"] = version.spec_schema_version = 1
    del raw["retrieval"]["knowledge_bindings"]
    raw["retrieval"] = {
        key: raw["retrieval"][key]
        for key in (
            "embedding_model",
            "reranker_model",
            "dense_top_k",
            "sparse_top_k",
            "candidate_top_k",
            "final_top_k",
            "knowledge_binding_mode",
            "knowledge_snapshot_ids",
            "knowledge_snapshots",
        )
    }
    raw["runtime"] = dict(
        max_steps=8,
        max_tool_calls=12,
        max_identical_calls=2,
        max_parallel_reads=3,
        context_budget=dict(
            reserved_output_tokens=2000, max_retrieval_tokens=5000, max_tool_result_tokens=4000
        ),
    )
    version.resolved_spec = raw
    version.resolved_spec_hash = canonical_json_hash(raw)
    rows = Mock()
    rows.scalars.return_value.all.return_value = [revision]
    session = MagicMock(
        scalar=AsyncMock(),
        execute=AsyncMock(return_value=rows),
    )
    session.__aenter__.return_value = session
    session.get = AsyncMock(return_value=None)
    session.commit = AsyncMock()
    session.refresh = AsyncMock(side_effect=lambda row: setattr(row, "id", uuid4()))
    runtime, _, factory = ordinary
    factory.return_value = session
    handler = AsyncMock(return_value={"results": []})
    runtime.tool_runtime.registry = ToolRegistry(handler_overrides={"search_knowledge": handler})
    runtime.tool_runtime.audit_sink = AsyncMock()
    runtime.tool_runtime.trace_sink = None
    ctx = ctx.model_copy(update={"permissions": ctx.permissions | {"agent_run"}})
    published_run_session(monkeypatch, session, ctx, version)
    run = await runtime.prepare_run(ctx, agent_version_id=version.id, input_text="test")
    assert run.effective_knowledge_snapshots == raw["retrieval"]["knowledge_snapshots"]
    graph = _AgentRunGraph(runtime, ctx, run)
    graph.step = AsyncMock()
    graph._stop_if_requested = AsyncMock(return_value=None)
    spec = parse_frozen_agent_spec(raw, workspace_id=version.workspace_id)
    state = runtime._initial_state(run, version.id)
    state.update(await graph.prepare(state))
    assert state["spec"] == spec
    state.update(
        pending_tool_calls=[
            dict(name="search_knowledge", arguments={"query": "q"}, tool_call_id="1")
        ],
    )
    result = await graph.read_execute(state)
    assert result["physical_read_count"] == handler.await_count == 1
    assert sum(call.args[0].is_update for call in session.scalar.await_args_list) == 1
    tool = handler.await_args.args[1]
    assert tool.snapshot_refs == tuple(raw["retrieval"]["knowledge_snapshots"])
    assert tool.revision_id == revision.id
    assert canonical_json_hash(raw) == run.resolved_spec_hash


def test_v1_cannot_supply_a_separate_latest_binding_to_experiment_freeze():
    agent = _agent()
    raw = _spec(agent)
    raw["spec_schema_version"] = 1
    raw["retrieval"]["knowledge_bindings"] = [
        dict(knowledge_base_id=str(uuid4()), binding_mode="LATEST")
    ]
    with pytest.raises(AgentHubError) as exc:
        parse_frozen_agent_spec(raw, workspace_id=agent.workspace_id)
    assert exc.value.code == "AGENT_VERSION_MODEL_BINDING_INVALID"


def _legacy_evaluation():
    agent = _agent()
    ctx = context(agent.workspace_id)
    rows, members, records = [], [], []
    for n in (2, 1):
        kb = UUID(int=n)
        items = [(uuid4(), uuid4())]
        row = SimpleNamespace(
            id=uuid4(),
            knowledge_base_id=kb,
            workspace_id=agent.workspace_id,
            content_hash=_content_hash(kb, items),
            snapshot_schema_version=1,
            created_at=datetime.now(UTC),
        )
        rows.append(row)
        members.append(items)
        records.append(
            dict(
                knowledge_base_id=str(kb),
                binding_mode="PINNED",
                snapshot_id=str(row.id),
                snapshot_content_hash=row.content_hash,
            )
        )
    raw = _spec(agent)
    raw.update(
        spec_schema_version=1,
        retrieval=dict(
            knowledge_binding_mode="PINNED",
            knowledge_snapshot_ids=[str(row.id) for row in rows],
            knowledge_snapshots=[
                dict(snapshot_id=str(row.id), snapshot_hash=row.content_hash) for row in rows
            ],
        ),
    )
    return ctx, raw, rows, members, records[::-1]


async def _replay(session, ctx, raw, records):
    spec = parse_frozen_agent_spec(raw, workspace_id=UUID(ctx.workspace_id))
    return await AgentRunService._validate_frozen_execution_snapshots(
        None, session, ctx, spec, AgentRunExecutionOverrides.for_evaluation(records)
    )


@pytest.mark.asyncio
async def test_legacy_evaluation_checks_members_and_matches_normalized_order():
    ctx, raw, rows, members, expected = _legacy_evaluation()
    digest = canonical_json_hash(raw)
    freeze = Mock(
        spec=["scalar", "execute"],
        scalar=AsyncMock(side_effect=rows),
        execute=AsyncMock(side_effect=members),
    )
    records = await ExperimentService()._freeze_knowledge(freeze, ctx, UUID(ctx.workspace_id), raw)
    assert records == expected
    replay = Mock(
        spec=["scalar", "execute"],
        scalar=AsyncMock(side_effect=rows[::-1]),
        execute=AsyncMock(side_effect=members[::-1]),
    )
    assert await _replay(replay, ctx, raw, records) == [
        dict(
            knowledge_base_id=str(row.knowledge_base_id),
            snapshot_id=str(row.id),
            snapshot_hash=row.content_hash,
        )
        for row in rows[::-1]
    ]
    assert freeze.execute.await_count == replay.execute.await_count == 2
    assert digest == canonical_json_hash(raw)


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["workspace", "members", "hash", "missing", "id"])
async def test_legacy_snapshot_drift_fails_freeze_and_replay(change):
    ctx, raw, rows, members, records = _legacy_evaluation()
    if change == "workspace":
        rows[0].workspace_id = uuid4()
    elif change == "members":
        members[0] = []
    elif change == "hash":
        rows[0].content_hash = "a" * 64
    elif change == "missing":
        rows[0] = None
    else:
        rows[0].id = uuid4()
    session = Mock(scalar=AsyncMock(side_effect=rows), execute=AsyncMock(side_effect=members))
    with pytest.raises(AgentHubError) as exc:
        await ExperimentService()._freeze_knowledge(session, ctx, UUID(ctx.workspace_id), raw)
    assert exc.value.code == "EVALUATION_KNOWLEDGE_SNAPSHOT_INVALID"
    session = Mock(
        scalar=AsyncMock(side_effect=rows[::-1]), execute=AsyncMock(side_effect=members[::-1])
    )
    with pytest.raises(AgentHubError) as exc:
        await _replay(session, ctx, raw, records)
    assert exc.value.code == "EXPERIMENT_REPRODUCIBILITY_VIOLATION"


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["kb", "duplicate", "mode", "hash", "snapshot"])
async def test_legacy_execution_cannot_substitute_override(change):
    ctx, raw, rows, members, records = _legacy_evaluation()
    if change == "kb":
        records[0]["knowledge_base_id"] = str(uuid4())
    elif change == "duplicate":
        records[1] = records[0]
        rows[0], members[0] = rows[1], members[1]
    elif change == "mode":
        records[0]["binding_mode"] = "LATEST"
    elif change == "hash":
        members[1] = []
        records[0]["snapshot_content_hash"] = rows[1].content_hash = _content_hash(
            rows[1].knowledge_base_id, []
        )
    else:
        rows[1].id = uuid4()
        records[0]["snapshot_id"] = str(rows[1].id)
    session = Mock(
        scalar=AsyncMock(side_effect=rows[::-1]), execute=AsyncMock(side_effect=members[::-1])
    )
    with pytest.raises(AgentHubError) as exc:
        await _replay(session, ctx, raw, records)
    assert exc.value.code == "EXPERIMENT_REPRODUCIBILITY_VIOLATION"


@pytest.mark.asyncio
async def test_legacy_freeze_rejects_conflicting_workspace_before_read():
    ctx, raw, _, _, _ = _legacy_evaluation()
    with pytest.raises(AgentHubError) as exc:
        await ExperimentService()._freeze_knowledge(Mock(spec=[]), ctx, uuid4(), raw)
    assert exc.value.code == "EVALUATION_AGENT_VERSION_INTEGRITY_ERROR"


@pytest.mark.asyncio
async def test_legacy_freeze_cannot_reinterpret_latest_as_pinned():
    ctx, raw, _, _, _ = _legacy_evaluation()
    raw["retrieval"]["knowledge_binding_mode"] = "LATEST"
    with pytest.raises(AgentHubError) as exc:
        await ExperimentService()._freeze_knowledge(Mock(spec=[]), ctx, UUID(ctx.workspace_id), raw)
    assert exc.value.code == "AGENT_VERSION_MODEL_BINDING_INVALID"
