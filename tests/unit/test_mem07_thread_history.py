"""MEM-07 exercises real SQL predicates and CE-01 storage without network calls."""

from contextlib import asynccontextmanager
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from packages.agent_runtime.memory_tools import (
    THREAD_HISTORY_SEARCH,
    thread_history_search_definition,
)
from packages.agent_runtime.runtime_graph import _AgentRunGraph
from packages.agent_runtime.tool_artifacts import RunToolArtifacts
from packages.agent_runtime.tool_offload import READ_ARTIFACT, read_tool_artifact_definition
from packages.core.errors.exceptions import AgentHubError
from packages.knowledge.blob_store import LocalBlobStore
from packages.threads.context import SqlAlchemyThreadContextProvider
from packages.tools.contracts import ToolResult


@pytest.fixture
def history(tmp_path):
    ws, actor, thread, version = (uuid4() for _ in range(4))
    runs = [uuid4() for _ in range(7)]
    engine = create_engine("sqlite://")
    with engine.begin() as db:
        db.exec_driver_sql("CREATE TABLE coach_bindings (thread_id PRIMARY KEY, revoked_at)")
        db.exec_driver_sql("CREATE TABLE coach_requests (thread_id)")
        db.exec_driver_sql("create table agent_threads (id, workspace_id, created_by)")
        db.exec_driver_sql(
            "insert into agent_threads values (?, ?, ?)", (thread.hex, ws.hex, actor.hex)
        )
        db.exec_driver_sql(
            "create table thread_turns (id, workspace_id, thread_id, sequence integer, "
            "user_input, agent_run_id, legacy_recovery_required)"
        )
        db.exec_driver_sql(
            "create table agent_runs (id, workspace_id, thread_id, thread_turn_id, "
            "input_text, final_output, created_by, status, agent_version_id, "
            "thread_history_evidence_registry, thread_history_transcript, "
            "effective_knowledge_snapshots, effective_wiki_publications, tool_call_count)"
        )
        for i, run in enumerate(runs, 1):
            turn = uuid4()
            question = f"budget {i}"
            db.exec_driver_sql(
                "insert into thread_turns values (?,?,?,?,?,?,?)",
                (turn.hex, ws.hex, thread.hex, i, question, run.hex, int(i == 5)),
            )
            db.exec_driver_sql(
                "insert into agent_runs values (?,?,?,?,?,?,?,?,?,null,null,'[]','[]',0)",
                (
                    run.hex,
                    ws.hex,
                    thread.hex,
                    turn.hex,
                    question,
                    "reply",
                    uuid4().hex if i == 3 else actor.hex,
                    "FAILED" if i == 4 else "SUCCEEDED",
                    version.hex,
                ),
            )

    @asynccontextmanager
    async def sessions():
        with Session(engine) as session:

            async def execute(stmt):
                return session.execute(stmt)

            yield SimpleNamespace(execute=execute)

    channels = {
        "run_id": str(runs[1]),
        "agent_version_id": str(version),
        "offloaded_tool_outputs": {},
    }

    @asynccontextmanager
    async def checkpointer():
        async def get(config):
            assert config["configurable"]["thread_id"] == f"{ws}:{runs[1]}"
            return SimpleNamespace(config=config, checkpoint={"channel_values": channels})

        yield SimpleNamespace(aget_tuple=get)

    service = SimpleNamespace(
        session_factory=sessions,
        thread_context_provider=SqlAlchemyThreadContextProvider(sessions),
        tool_artifact_store=LocalBlobStore(tmp_path),
        checkpoint_adapter=SimpleNamespace(
            checkpointer=checkpointer,
            config_for_run=lambda w, r: {
                "configurable": {"thread_id": f"{w}:{r}", "checkpoint_ns": ""}
            },
        ),
    )
    context = SimpleNamespace(
        user_id=str(actor),
        workspace_id=str(ws),
        permissions={"agent_run", "workspace_read", "tool_run"},
    )
    run = SimpleNamespace(
        id=runs[5], workspace_id=ws, created_by=actor, thread_id=thread, agent_version_id=version
    )
    state = {
        "run_id": str(run.id),
        "agent_version_id": str(version),
        "runtime": {
            "memory": {"thread_history_search": True},
            "tool_output_offload": {"enabled": True},
        },
        "tool_definitions": {
            THREAD_HISTORY_SEARCH: thread_history_search_definition(),
            READ_ARTIFACT: read_tool_artifact_definition(identity=READ_ARTIFACT),
            "lookup": object(),
        },
    }
    yield _AgentRunGraph(service, context, run), state, channels, runs[1]
    engine.dispose()


async def search(history, **arguments):
    graph, state, _, _ = history
    return await graph._search_thread_history(
        arguments, workspace_id=graph.run.workspace_id, state=state
    )


@pytest.mark.asyncio
async def test_window_and_scoped_hybrid(history):
    graph, _, _, _ = history
    legacy = await search(history, query="budget")
    assert [t["sequence"] for t in legacy.data["turns"]] == [2, 1]
    assert set(legacy.data["turns"][0]) == {
        "sequence",
        "user_input",
        "final_output",
        "matched_terms",
    }
    window = await search(history, turn_index_start=2, turn_index_end=7)
    assert [t["turn_index"] for t in window.data["turns"]] == [2]
    docs = []

    def score(query, candidates):
        docs.extend(candidates)
        return [0.9]

    provider = graph.service.thread_context_provider
    provider._semantic_scorer = SimpleNamespace(score_documents=score)
    hybrid = await search(history, query="cost", turn_index_start=2, mode="hybrid")
    assert hybrid.data["turns"][0]["sequence"] == 2
    assert docs == ["budget 2\nreply"]
    assert (await search(history, query="cost", mode="keyword")).data["turns"] == []
    assert len(docs) == 1
    for override in (
        {"actor_id": uuid4()},
        {"workspace_id": uuid4()},
        {"thread_id": uuid4()},
        {"before_run_id": uuid4()},
    ):
        scope = dict(
            actor_id=graph.run.created_by,
            workspace_id=graph.run.workspace_id,
            thread_id=graph.run.thread_id,
            before_run_id=graph.run.id,
        )
        assert await provider.search(**(scope | override), query="budget", limit=5) == ()
    assert len(docs) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "args",
    [
        {},
        {"turn_index_start": True},
        {"turn_index_start": 2, "turn_index_end": 1},
        {"turn_index_end": 0},
        {"query": "x", "blob_key": "bad"},
        {"query": "budget", "include_tool_results": 1},
    ],
)
async def test_invalid(history, args):
    assert (await search(history, **args)).error_code == "TOOL_ARGUMENT_INVALID"


@pytest.mark.asyncio
async def test_handoff_and_reauthorization(history):
    graph, state, channels, old_run = history
    manifests = channels["offloaded_tool_outputs"]
    store = RunToolArtifacts(graph.service.tool_artifact_store, graph.run.workspace_id, old_run)
    await store.stage(
        name="lookup",
        result=ToolResult.success("abcdef" * 200),
        config={"threshold_bytes": 1},
        budget=1000,
        manifests=manifests,
    )
    result = await search(history, turn_index_start=2, include_tool_results=True)
    item = result.data["turns"][0]["tool_results"][0]
    assert set(item) == {"tool", "artifact_ref", "size_bytes"}
    ref = item["artifact_ref"]

    async def read(value):
        return await graph._read_scoped_artifact(
            state, {"artifact_ref": value, "offset": 1, "limit": 3}, budget=1000
        )

    assert (await read(ref))["content"] == "bcd"
    for bad in (
        "../../bad",
        ref.replace("history-2-", "history-3-"),
        ref + "x",
        next(iter(manifests)),
    ):
        assert (await read(bad))["error_code"] == "ARTIFACT_NOT_FOUND"
    channels["run_id"] = str(uuid4())
    assert (await read(ref))["error_code"] == "ARTIFACT_NOT_FOUND"
    channels["run_id"] = str(old_run)
    next(iter(manifests.values()))["digest"] = "0" * 64
    assert (await read(ref))["error_code"] == "ARTIFACT_NOT_FOUND"
    graph.context.permissions.remove("tool_run")
    with pytest.raises(AgentHubError):
        await read(ref)
    assert (
        await search(history, query="budget", include_tool_results=True)
    ).error_code == "FORBIDDEN"
    graph.context.user_id = str(uuid4())
    assert (await search(history, query="budget")).error_code == "FORBIDDEN"


@pytest.mark.asyncio
async def test_hybrid_keeps_older_keyword_hits(history, monkeypatch):
    graph, _, _, _ = history
    monkeypatch.setattr("packages.threads.context._HISTORY_SEMANTIC_CANDIDATE_CAP", 1)
    graph.service.thread_context_provider._semantic_scorer = SimpleNamespace(
        score_documents=lambda query, docs: [0.9]
    )
    result = await search(history, query="budget", mode="hybrid")
    assert [t["sequence"] for t in result.data["turns"]] == [2, 1]
    assert (await search(history, query="budget")).data["match_count"] == 1


@pytest.mark.asyncio
async def test_scope_and_offload_gates(history):
    graph, state, _, _ = history
    state["runtime"]["tool_output_offload"]["enabled"] = False
    assert (
        await search(history, query="budget", include_tool_results=True)
    ).error_code == "FORBIDDEN"
    assert (await search(history, query="budget")).data["match_count"] == 2
    for key in ("run_id", "agent_version_id"):
        original = state[key]
        state[key] = str(uuid4())
        assert (await search(history, query="budget")).error_code == "FORBIDDEN"
        state[key] = original
    for permission in ("workspace_read", "agent_run"):
        graph.context.permissions.remove(permission)
        assert (await search(history, query="budget")).error_code == "FORBIDDEN"
        graph.context.permissions.add(permission)


@pytest.mark.asyncio
async def test_missing_source_session_cannot_authorize_search_hits(history):
    graph, _, _, _ = history
    graph.service.session_factory = None
    result = await search(history, query="budget")
    assert result.data["match_count"] == 0
    assert not result.data["turns"]
