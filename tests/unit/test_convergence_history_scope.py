"""Exercise real history queries against an in-memory SQLite fixture."""

from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from packages.agent_runtime.models import AgentRun
from packages.agent_runtime.work_layer import ThreadHistorySourceIntegrityError
from packages.artifacts.models import Artifact
from packages.threads.context import SqlAlchemyThreadContextProvider
from packages.threads.models import ThreadTurn
from tests.unit.test_memory_and_history_semantic import _SemanticStubEmbedder


class CoachHistory(SqlAlchemyThreadContextProvider):
    coach_only = True


@pytest.fixture
def history():
    ws, actor, thread, version, prior, current = (uuid4() for _ in range(6))
    engine = create_engine("sqlite://")
    with engine.begin() as db:
        db.connection.driver_connection.create_function(
            "octet_length", 1, lambda s: len(s.encode()) if s is not None else None
        )
        db.exec_driver_sql("CREATE TABLE coach_bindings (thread_id PRIMARY KEY, revoked_at)")
        db.exec_driver_sql("CREATE TABLE coach_requests (thread_id)")
        db.exec_driver_sql("CREATE TABLE agent_threads (id, workspace_id, created_by)")
        db.exec_driver_sql(
            "INSERT INTO agent_threads VALUES (?, ?, ?)", (thread.hex, ws.hex, actor.hex)
        )
        for model in (ThreadTurn, AgentRun, Artifact):
            columns = ", ".join(f'"{c.name}"' for c in model.__table__.columns)
            db.exec_driver_sql(f"CREATE TABLE {model.__tablename__} ({columns})")
        for sequence, run in enumerate((prior, current), 1):
            turn = uuid4()
            db.exec_driver_sql(
                "INSERT INTO thread_turns (id,workspace_id,thread_id,sequence,agent_run_id,"
                "user_input,legacy_recovery_required) VALUES (?,?,?,?,?,'budget',0)",
                (turn.hex, ws.hex, thread.hex, sequence, run.hex),
            )
            db.exec_driver_sql(
                "INSERT INTO agent_runs (id,workspace_id,thread_id,thread_turn_id,created_by,"
                "agent_version_id,status,input_text,final_output,tool_call_count,"
                "effective_knowledge_snapshots,effective_wiki_publications) "
                "VALUES (?,?,?,?,?,?,'SUCCEEDED','budget','synthetic reply',0,'[]','[]')",
                (run.hex, ws.hex, thread.hex, turn.hex, actor.hex, version.hex),
            )
        db.exec_driver_sql(
            "INSERT INTO artifacts (id,workspace_id,thread_id,run_id,type,title,content,created_at)"
            " VALUES (?,?,?,?,'paper','synthetic artifact','{}',CURRENT_TIMESTAMP)",
            (uuid4().hex, ws.hex, thread.hex, prior.hex),
        )

    @asynccontextmanager
    async def sessions():
        with Session(engine) as db:

            async def execute(stmt):
                if getattr(stmt, "text", "").startswith("SET TRANSACTION"):
                    return  # PostgreSQL isolation command only. Execute every read.
                return db.execute(stmt)

            yield SimpleNamespace(
                execute=execute,
                scalar=AsyncMock(wraps=db.scalar),
                scalars=AsyncMock(wraps=db.scalars),
            )

    try:
        yield SimpleNamespace(
            engine=engine,
            sessions=sessions,
            scope={"workspace_id": ws, "thread_id": thread},
            actor=actor,
            prior=prior,
            current=current,
        )
    finally:
        engine.dispose()


async def _check_reads(history, provider, allowed):
    scope = history.scope
    bound = dict(**scope, before_run_id=history.current)
    assert await provider.current_turn_sequence(**bound) == (2 if allowed else None)
    direct = await provider.conversation_before_sequence(**scope, sequence=2, max_turns=1)
    linked = await provider.conversation(**bound, max_turns=1)
    frozen = await provider.history_sources(**bound, max_turns=1)
    for result in (direct, linked, frozen):
        assert result.turns_available == int(allowed)
        assert [turn.run_id for turn in result.turns] == ([history.prior] if allowed else [])
        if allowed:
            assert result.turns[0].final_output == "synthetic reply"
            assert "synthetic artifact" in str(result.turns[0].artifact_refs)
    assert bool(frozen.source_manifest) == allowed
    hits = await provider.search_before_sequence(**scope, sequence=2, query="budget", limit=1)
    assert [hit.sequence for hit in hits] == ([1] if allowed else [])
    for mode in ("keyword", "hybrid"):
        hits = await provider.search(
            **bound, query="budget", limit=1, actor_id=history.actor, mode=mode
        )
        assert [hit.run_id for hit in hits] == ([history.prior] if allowed else [])
    async with history.sessions() as session:
        sources = await provider.model_evidence_sources(session, **scope, run_ids=[history.prior])
        assert sources == ({history.prior: None} if allowed else {})
        positions = await provider.linked_history_sources(session, **scope, positions=[1])
        assert positions == ({1: (history.prior, None)} if allowed else {})
    if allowed:
        manifest = frozen.source_manifest.to_manifest()
        replay = await provider.replay_history_sources(manifest=manifest)
        assert replay.turns == frozen.turns
        return manifest


@pytest.mark.asyncio
async def test_reserved_history_is_never_ordinary_and_revocation_blocks_both(history):
    ordinary_embedder = _SemanticStubEmbedder()
    ordinary = SqlAlchemyThreadContextProvider(history.sessions, embedder=ordinary_embedder)
    coach_embedder = _SemanticStubEmbedder()
    coach = CoachHistory(history.sessions, embedder=coach_embedder)
    normal_manifest = await _check_reads(history, ordinary, True)
    ordinary_calls = ordinary_embedder.doc_calls
    assert ordinary_calls > 0
    await _check_reads(history, coach, False)
    assert coach_embedder.doc_calls == 0
    with history.engine.begin() as db:
        db.exec_driver_sql(
            "INSERT INTO coach_bindings VALUES (?,NULL)", (history.scope["thread_id"].hex,)
        )
    await _check_reads(history, ordinary, False)
    with pytest.raises(ThreadHistorySourceIntegrityError):
        await ordinary.replay_history_sources(manifest=normal_manifest)
    coach_manifest = await _check_reads(history, coach, True)
    assert coach_embedder.doc_calls > 0
    coach_calls = coach_embedder.doc_calls
    with history.engine.begin() as db:
        db.exec_driver_sql("UPDATE coach_bindings SET revoked_at=CURRENT_TIMESTAMP")
    for provider in (ordinary, coach):
        await _check_reads(history, provider, False)
        with pytest.raises(ThreadHistorySourceIntegrityError):
            await provider.replay_history_sources(manifest=coach_manifest)
    assert ordinary_embedder.doc_calls == ordinary_calls
    assert coach_embedder.doc_calls == coach_calls


@pytest.mark.asyncio
async def test_request_without_binding_is_not_ordinary_or_active_coach_history(history):
    with history.engine.begin() as db:
        db.exec_driver_sql(
            "INSERT INTO coach_requests VALUES (?)", (history.scope["thread_id"].hex,)
        )
    for provider in (SqlAlchemyThreadContextProvider, CoachHistory):
        await _check_reads(history, provider(history.sessions), False)


@pytest.mark.asyncio
async def test_sequence_only_history_checks_scope_without_parent_row(history):
    with history.engine.begin() as db:
        db.exec_driver_sql("DELETE FROM agent_threads")
    provider = SqlAlchemyThreadContextProvider(history.sessions)
    scope = dict(**history.scope, sequence=2)
    assert (await provider.conversation_before_sequence(**scope, max_turns=1)).turns
    assert await provider.search_before_sequence(**scope, query="budget", limit=1)
    with history.engine.begin() as db:
        db.exec_driver_sql(
            "INSERT INTO coach_bindings VALUES (?,CURRENT_TIMESTAMP)",
            (scope["thread_id"].hex,),
        )
    for reader in (provider, CoachHistory(history.sessions)):
        assert not (await reader.conversation_before_sequence(**scope, max_turns=1)).turns
        assert not await reader.search_before_sequence(**scope, query="budget", limit=1)
