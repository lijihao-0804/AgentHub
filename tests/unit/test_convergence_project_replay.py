"""Synthetic Coach project history in SQLite. No provider, HTTP or persistent store."""

from datetime import UTC, datetime
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy import JSON, Column, MetaData, Table, select
from sqlalchemy.dialects.postgresql import JSONB

from apps.api.coach_runtime import _CoachHistory
from apps.api.coach_turns import require_coach_run
from apps.api.routes.agent_runs import _run_response
from packages.agent_runtime.coach_scope import resolve_coach_turn
from packages.agent_runtime.history_transcript import build_turn_transcript
from packages.agent_runtime.models import AgentRun
from packages.agent_runtime.runtime_graph_history import _RuntimeGraphHistoryMixin
from packages.agent_runtime.runtime_graph_inference import _persistent_messages
from packages.agent_runtime.runtime_service import AgentRunService
from packages.agent_runtime.turn_material import TurnMaterial, bind_turn_material, prepare_material
from packages.artifacts.models import Artifact
from packages.core.canonical.json_hash import canonical_json_hash
from packages.core.errors.exceptions import AgentHubError
from packages.core.project_material import (
    PROJECT_REQUEST,
    cited_probe,
    parse_material,
    select_evidence,
    selection_data,
    selection_task,
)
from packages.model_gateway.contracts import ModelMessage
from packages.observability.runs import _run_projection
from packages.threads.coach_models import CoachBinding
from packages.threads.coach_requests import CoachRequest, reserve_request
from packages.threads.context import SqlAlchemyThreadContextProvider
from packages.threads.models import AgentThread, ThreadTurn
from packages.threads.service import ThreadService, _input_hash
from tests.unit.test_coach_v1_replay import store

__all__ = ["store"]
pytestmark = pytest.mark.asyncio


def _seed(s):
    brief = "【S8】本人：负责合成缓存回填 ReplayCanary。"
    source = select_evidence(parse_material(brief))
    s.digest = canonical_json_hash(
        {
            "input_text": PROJECT_REQUEST,
            "evidence": {"learning_facts": {"project": {"material": brief}}},
        }
    )
    material = TurnMaterial(
        s.run, selection_data(source), model_task=selection_task(source), project_source=source
    )
    original = ModelMessage("user", PROJECT_REQUEST)
    with bind_turn_material(material):
        delivered = prepare_material([original], material, run_id=s.run)
        assert "ReplayCanary" in delivered[-1].content
        saved = _persistent_messages({"messages": [original]}, SimpleNamespace(messages=delivered))
        assert saved == [original]
    question = cited_probe(source, "A")
    assert "ReplayCanary" not in question and "【S8】" in question
    now = datetime.now(UTC)
    next_run, next_turn, next_token = uuid4(), uuid4(), uuid4().hex
    transcript = build_turn_transcript(
        run_id=s.run, turn_id=s.turn, messages=[*saved, ModelMessage("assistant", question)]
    ).to_payload()
    assert "ReplayCanary" not in str(transcript)
    with s.engine.begin() as db:
        Table(
            Artifact.__tablename__,
            MetaData(),
            *(
                Column(c.name, JSON() if isinstance(c.type, JSONB) else c.type)
                for c in Artifact.__table__.columns
            ),
        ).create(db)
        db.execute(
            s.tables[AgentThread]
            .update()
            .values(kind="general", title="Learning session", created_at=now, updated_at=now)
        )
        db.execute(s.tables[CoachBinding].update().values(created_at=now))
        db.execute(s.tables[CoachRequest].update().values(digest=s.digest))
        db.execute(
            s.tables[CoachRequest].insert(),
            dict(
                s.rows[CoachRequest],
                client_token=next_token,
                digest=canonical_json_hash(
                    {"input_text": s.rows[AgentRun]["input_text"], "evidence": {}}
                ),
            ),
        )
        db.execute(
            s.tables[ThreadTurn]
            .update()
            .values(
                sequence=1,
                user_input=PROJECT_REQUEST,
                input_hash=_input_hash(PROJECT_REQUEST),
                created_at=now,
            )
        )
        db.execute(
            s.tables[AgentRun]
            .update()
            .values(
                input_text=PROJECT_REQUEST,
                final_output=question,
                thread_history_transcript=transcript,
                status="SUCCEEDED",
                event_log_complete=True,
                effective_knowledge_snapshots=[],
                effective_wiki_publications=[],
                model_step_count=1,
                tool_call_count=0,
                created_at=now,
                started_at=now,
                completed_at=now,
            )
        )
        db.execute(
            s.tables[ThreadTurn].insert(),
            dict(
                s.rows[ThreadTurn],
                id=next_turn,
                sequence=2,
                input_hash=_input_hash(s.rows[ThreadTurn]["user_input"]),
                agent_run_id=next_run,
                client_token=next_token,
                created_at=now,
            ),
        )
        db.execute(
            s.tables[AgentRun].insert(),
            dict(
                s.rows[AgentRun],
                id=next_run,
                thread_turn_id=next_turn,
                created_at=now,
                started_at=now,
                effective_knowledge_snapshots=[],
                model_step_count=0,
                tool_call_count=0,
            ),
        )
        runs = s.tables[AgentRun]
        current = db.execute(select(runs).where(runs.c.id == next_run)).mappings().one()
    s.context.permissions = frozenset({"workspace_read", "agent_run"})
    return SimpleNamespace(**current), question


def _revoke(s):
    with s.engine.begin() as db:
        db.execute(s.tables[CoachBinding].update().values(revoked_at=datetime.now(UTC)))


async def _history(s, run, provider):
    graph = _RuntimeGraphHistoryMixin()
    graph.run = run
    graph.context = s.context
    graph.service = SimpleNamespace(
        thread_context_provider=provider(s.factory),
        thread_context_max_turns=4,
        session_factory=s.factory,
    )
    messages, _ = await graph._thread_history(run.workspace_id)
    return [message.content for message in messages]


async def test_project_answer_excluded_and_revoked_coach_binding_hides_replay(store):
    s = store
    run, question = _seed(s)

    async def resolve(context):
        return await resolve_coach_turn(s.factory, context, **s.keys, client_token=s.token)

    async def read(context):
        return await require_coach_run(s.factory, context, **s.keys, run_id=s.run)

    assert await resolve(s.context) == (s.run, s.turn)
    assert (await read(s.context)).final_output == question
    other = SimpleNamespace(**dict(vars(s.context), user_id=str(uuid4())))
    for operation in (resolve, read):
        await _hidden(operation(other), question)
    assert await _history(s, run, _CoachHistory) == []
    _revoke(s)
    for operation in (resolve, read):
        await _hidden(operation(s.context), question)
    for digest in (s.digest, "c" * 64):
        with pytest.raises(AgentHubError) as hidden:
            await reserve_request(
                s.factory, s.context, thread_id=run.thread_id, client_token=s.token, digest=digest
            )
        assert hidden.value.status_code == 404
    assert await _history(s, run, _CoachHistory) == []


async def _hidden(operation, question):
    with pytest.raises(AgentHubError) as hidden:
        await operation
    assert hidden.value.status_code == 404
    for text in (question, PROJECT_REQUEST, "ReplayCanary"):
        assert text not in str(vars(hidden.value))


@pytest.fixture(params=["active", "revoked"])
def bound(store, request):
    s = store
    run, question = _seed(s)
    if request.param == "revoked":
        _revoke(s)
    return s, run, question


async def test_debug_projection_and_viewer_never_include_project_question(bound):
    s, run, question = bound
    s.context.permissions = frozenset({"workspace_read"})
    async with s.factory() as db:
        historical = await db.scalar(select(AgentRun).where(AgentRun.id == s.run))
    assert historical.final_output == question
    debug = _run_projection(historical, agent_version_number=1, approval_summary={})
    assert "final_output" not in debug and "input_text" not in debug
    viewer = _run_response(s.context, historical)
    assert viewer.final_output is viewer.input_text is None
    await _hidden(ThreadService(s.factory).turn_summaries(s.context, run.thread_id), question)


@pytest.mark.parametrize("reader", ["actor", "peer"])
@pytest.mark.parametrize(
    "method", ["get_run", "get_thread", "list_turns", "turn_summaries", "list_threads"]
)
async def test_ordinary_workspace_reads_exclude_coach(bound, reader, method):
    s, run, question = bound
    if reader == "peer":
        s.context.user_id = str(uuid4())
    service = ThreadService(s.factory)
    if method == "get_run":
        await _hidden(AgentRunService(s.factory).get_run(s.context, s.run), question)
    elif method == "list_threads":
        assert await service.list_threads(s.context, include_turn_count=True) == []
    else:
        await _hidden(getattr(service, method)(s.context, run.thread_id), question)


async def test_ordinary_model_history_excludes_coach(bound):
    s, run, _ = bound
    assert await _history(s, run, SqlAlchemyThreadContextProvider) == []


async def test_ordinary_token_replay_excludes_coach(bound):
    s, run, question = bound
    await _hidden(
        ThreadService(s.factory).token_turn(
            s.context, run.thread_id, s.token, user_input=PROJECT_REQUEST
        ),
        question,
    )


async def test_ordinary_evidence_lookup_excludes_coach(bound):
    s, run, _ = bound
    async with s.factory() as db:
        sources = await SqlAlchemyThreadContextProvider.model_evidence_sources(
            db, workspace_id=run.workspace_id, thread_id=run.thread_id, run_ids=[s.run]
        )
    assert s.run not in sources


async def test_ordinary_history_window_excludes_coach(bound):
    s, run, _ = bound
    history = await SqlAlchemyThreadContextProvider(s.factory).conversation_before_sequence(
        workspace_id=run.workspace_id, thread_id=run.thread_id, sequence=2, max_turns=4
    )
    assert not history.turns


async def test_ordinary_history_search_excludes_coach(bound):
    s, run, _ = bound
    hits = await SqlAlchemyThreadContextProvider(s.factory).search_before_sequence(
        workspace_id=run.workspace_id, thread_id=run.thread_id, sequence=2, query="缓存", limit=4
    )
    assert not hits


async def test_identical_text_in_separate_ordinary_thread_remains_readable(store):
    s = store
    run, question = _seed(s)
    thread_id, turn_id, run_id = uuid4(), uuid4(), uuid4()
    # Same actor, agent and wording. Only the original thread has a Coach binding.
    with s.engine.begin() as db:
        for model, old_id, changes in (
            (AgentThread, run.thread_id, dict(id=thread_id)),
            (
                ThreadTurn,
                s.turn,
                dict(
                    id=turn_id, thread_id=thread_id, agent_run_id=run_id, client_token=uuid4().hex
                ),
            ),
            (
                AgentRun,
                s.run,
                dict(
                    id=run_id,
                    thread_id=thread_id,
                    thread_turn_id=turn_id,
                    thread_history_transcript=build_turn_transcript(
                        run_id=run_id,
                        turn_id=turn_id,
                        messages=[
                            ModelMessage("user", PROJECT_REQUEST),
                            ModelMessage("assistant", question),
                        ],
                    ).to_payload(),
                ),
            ),
        ):
            table = s.tables[model]
            row = db.execute(select(table).where(table.c.id == old_id)).mappings().one()
            db.execute(table.insert(), dict(row, **changes))
    threads = ThreadService(s.factory)
    assert [t.id for t in await threads.list_threads(s.context)] == [thread_id]
    assert (await AgentRunService(s.factory).get_run(s.context, run_id)).final_output == question
    provider = SqlAlchemyThreadContextProvider(s.factory)
    key = dict(workspace_id=run.workspace_id, thread_id=thread_id, sequence=2)
    history = await provider.conversation_before_sequence(**key, max_turns=4)
    assert [t.final_output for t in history.turns] == [question]
    assert await provider.search_before_sequence(**key, query="缓存", limit=4)
