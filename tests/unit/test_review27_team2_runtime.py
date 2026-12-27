"""Review 27 group 2. Local transaction tests with synthetic rows only."""

from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from sqlalchemy import JSON, Column, MetaData, Table, create_engine, select
from sqlalchemy.dialects import postgresql
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session

from apps.worker.tasks import summary_leases
from packages.agent_runtime import runtime_service
from packages.agent_runtime.models import AgentRun, AgentVersion
from packages.agent_runtime.runtime_graph_summary import _RuntimeGraphSummaryMixin
from packages.agent_runtime.summary_models import ThreadSummaryDispatch, ThreadSummaryJob
from packages.agent_runtime.work_layer import ThreadHistorySourceManifest
from packages.control_plane.services import TenantService
from packages.core.canonical.json_hash import canonical_json_hash
from packages.core.errors.exceptions import AgentHubError
from packages.evaluation.thread_adapter import ThreadProtection
from packages.handoffs.models import HandoffCase
from packages.threads.coach_models import CoachBinding
from packages.threads.coach_requests import CoachRequest
from packages.threads.context import SqlAlchemyThreadContextProvider
from packages.threads.models import AgentThread, ThreadTurn
from packages.threads.service import ThreadService
from packages.threads.summary_eligibility import ThreadSummaryEligibilityRecord, lock_review_sources

pytestmark = pytest.mark.asyncio


def _sql(statement):
    return str(statement.compile(dialect=postgresql.dialect()))


@pytest.fixture
def db():
    engine = create_engine("sqlite://")
    metadata = MetaData()
    models = (
        AgentThread,
        ThreadTurn,
        AgentRun,
        AgentVersion,
        HandoffCase,
        ThreadSummaryJob,
        ThreadSummaryDispatch,
        ThreadSummaryEligibilityRecord,
        CoachBinding,
        CoachRequest,
    )
    tables = {
        model: Table(
            model.__tablename__,
            metadata,
            *(
                Column(
                    c.name,
                    JSON() if isinstance(c.type, JSONB) else c.type,
                    primary_key=c.primary_key,
                )
                for c in model.__table__.columns
            ),
        )
        for model in models
    }
    metadata.create_all(engine)
    scope = NS(workspace_id=uuid4(), thread_id=uuid4(), actor=uuid4(), tables=tables, engine=engine)
    scope.context = NS(workspace_id=str(scope.workspace_id), permissions={"agent_run"})

    @asynccontextmanager
    async def factory():
        # A one-connection budget. Nested discovery/recovery must not overlap.
        assert not getattr(scope, "active", False)
        scope.active = True
        try:
            with Session(engine, expire_on_commit=False) as session:
                api = NS(
                    **{
                        name: AsyncMock(wraps=getattr(session, name))
                        for name in (
                            "scalar",
                            "scalars",
                            "execute",
                            "flush",
                            "commit",
                            "delete",
                            "refresh",
                            "rollback",
                        )
                    },
                    get=AsyncMock(return_value=None),
                    add=session.add,
                    expunge=session.expunge,
                )

                @asynccontextmanager
                async def begin():
                    with session.begin():
                        yield

                api.begin = begin
                yield api
        finally:
            scope.active = False

    scope.factory = factory
    with engine.begin() as conn:
        conn.execute(
            tables[AgentThread]
            .insert()
            .values(workspace_id=scope.workspace_id, id=scope.thread_id, created_by=scope.actor)
        )
    yield scope
    engine.dispose()


@pytest.mark.parametrize(
    "status",
    [
        "RUNNING",
        "WAITING_APPROVAL",
        "CANCEL_REQUESTED",
        "NEEDS_ATTENTION",
        "FAILED",
        "CANCELLED",
        "SUCCEEDED",
    ],
)
async def test_delete_checks_forward_link_without_requiring_a_reverse_pointer(db, status):
    thread = db.tables[AgentThread]
    with db.engine.begin() as conn:
        conn.execute(
            db.tables[AgentRun]
            .insert()
            .values(id=uuid4(), workspace_id=db.workspace_id, thread_id=db.thread_id, status=status)
        )
        conn.execute(
            db.tables[AgentRun]
            .insert()
            .values(id=uuid4(), workspace_id=db.workspace_id, thread_id=uuid4(), status="RUNNING")
        )
    service = ThreadService(db.factory, thread_protection=AsyncMock())
    blocked = status not in {"SUCCEEDED", "CANCELLED", "FAILED"}
    if blocked:
        with pytest.raises(AgentHubError) as exc:
            await service.delete_thread(db.context, db.thread_id)
        assert (exc.value.status_code, exc.value.code) == (409, "THREAD_RUN_ACTIVE")
    else:
        await service.delete_thread(db.context, db.thread_id)
    with db.engine.connect() as conn:
        assert (conn.scalar(select(thread.c.id)) is not None) == blocked


async def test_worker_recovers_only_expired_ownership_once_and_never_redispatches(db):
    job = db.tables[ThreadSummaryJob]
    dispatch = db.tables[ThreadSummaryDispatch]
    now = datetime.now(UTC)
    ids = [uuid4() for _ in range(5)]
    statuses = ["CLAIMED", "DISPATCH_INTENT", "RESPONSE_STORED", "VALIDATED", "CLAIMED"]
    with db.engine.begin() as conn:
        for index, status in enumerate(statuses):
            scope = dict(
                workspace_id=db.workspace_id, thread_id=db.thread_id if index < 3 else uuid4()
            )
            dispatch_id = uuid4() if index == 1 else None
            conn.execute(
                job.insert().values(
                    **scope,
                    id=ids[index],
                    status=status,
                    lease_token="owner",
                    lease_expires_at=now + timedelta(hours=1 if index == 4 else -1),
                    dispatch_id=dispatch_id,
                    budget_reserved=status != "CLAIMED",
                    response_id=uuid4() if index in {2, 3} else None,
                )
            )
            if dispatch_id:
                conn.execute(
                    dispatch.insert().values(
                        **scope, id=dispatch_id, job_id=ids[index], outcome="DISPATCHED"
                    )
                )
    assert await summary_leases.sweep(db.factory) == 4
    assert await summary_leases.sweep(db.factory) == 0
    with db.engine.connect() as conn:
        results = {r.id: (r.status, r.lease_token) for r in conn.execute(select(job))}
        assert [results[id_] for id_ in ids] == [
            ("QUEUED", None),
            ("UNKNOWN_OUTCOME", None),
            ("RESPONSE_STORED", None),
            ("VALIDATED", None),
            ("CLAIMED", "owner"),
        ]
        assert conn.scalar(select(dispatch.c.outcome)) == "UNKNOWN_OUTCOME"


async def test_frozen_replay_uses_supplied_session_and_keeps_watermark_check():
    provider = SqlAlchemyThreadContextProvider(MagicMock(side_effect=AssertionError("checkout")))
    manifest = ThreadHistorySourceManifest.empty(
        workspace_id=uuid4(),
        thread_id=uuid4(),
        before_run_id=uuid4(),
        max_turns=2,
        max_turns_scanned=2,
        max_artifacts=2,
        artifact_page_size=2,
    )
    session = AsyncMock(spec=AsyncSession)
    session.scalar.side_effect = [1, 2]
    replay = await provider.replay_history_sources_in_session(
        session, manifest=manifest.to_manifest()
    )
    assert replay.source_manifest == manifest
    with pytest.raises(ValueError, match="watermark"):
        await provider.replay_history_sources_in_session(session, manifest=manifest.to_manifest())
    session.execute.assert_not_awaited()


async def test_summary_fences_thread_then_turns_then_runs_and_shares_grants(monkeypatch):
    actor = uuid4()
    scope = NS(workspace_id=uuid4(), thread_id=uuid4())
    run = NS(
        id=uuid4(),
        thread_turn_id=uuid4(),
        created_by=actor,
        execution_owner="lease",
        execution_lease_expires_at=datetime.now(UTC) + timedelta(minutes=1),
        status="RUNNING",
    )
    source = NS(run_id=uuid4(), turn_id=uuid4(), artifact_identities=[])
    manifest = NS(selected_sources=(source,), scope=scope)
    graph = _RuntimeGraphSummaryMixin()
    graph.execution_owner_token = "lease"
    graph.run = run
    context = NS(
        user_id=str(actor),
        request_id="test",
        organization=NS(principal=NS(trace_id="synthetic")),
        permissions={"agent_run"},
        execution_origin="API",
    )
    graph.context = context
    graph.service = NS(_restore_origin=AsyncMock(return_value=context))
    monkeypatch.setattr(
        TenantService, "get_workspace_access", AsyncMock(return_value=NS(context=context))
    )
    session = MagicMock(spec=AsyncSession)
    session.scalar.side_effect = [
        scope.thread_id,
        True,
        NS(organization_id=uuid4()),
        NS(),
        NS(),
    ]
    turn_ids = [run.thread_turn_id, source.turn_id]
    session.scalars.side_effect = [turn_ids, [run, NS(id=source.run_id)], [], []]
    await graph._lock_summary_validation_records(
        session, binding=scope, manifest=manifest, trigger_run=run
    )
    sql = [_sql(c.args[0]) for c in session.mock_calls if c[0] in {"scalar", "scalars"}]
    for statement, table in zip(
        sql[:3], ("agent_threads", "thread_turns", "agent_runs"), strict=True
    ):
        assert f"FROM {table}" in statement and "FOR UPDATE" in statement
    assert "ORDER BY thread_turns.id" in sql[1] and "ORDER BY agent_runs.id" in sql[2]
    assert "FROM workspaces" in sql[4]
    assert all("FOR SHARE" in statement for statement in sql[3:7])
    graph.service._restore_origin.assert_awaited_once_with(session, context, run)


async def test_review_rechecks_trigger_after_sorted_source_locks():
    session = MagicMock(spec=AsyncSession)
    run = NS(id=uuid4(), thread_turn_id=uuid4(), effective_thread_history_snapshot={"source": 1})
    scope = NS(workspace_id=uuid4(), thread_id=uuid4())
    manifest = NS(selected_sources=(), scope=scope)
    session.scalars.side_effect = [[run.thread_turn_id], [run.id]]
    session.scalar.return_value = {"source": 2}
    with pytest.raises(ValueError, match="changed"):
        await lock_review_sources(session, trigger=run, manifest=manifest)
    statements = [_sql(c.args[0]) for c in session.scalars.await_args_list]
    assert "ORDER BY thread_turns.id FOR SHARE" in statements[0]
    assert "ORDER BY agent_runs.id FOR SHARE" in statements[1]


async def test_run_preparation_fences_eval_before_thread():
    session = MagicMock(spec=AsyncSession)
    await ThreadProtection().lock_run_scope(session, workspace_id=uuid4(), thread_id=uuid4())
    parent, thread = [_sql(c.args[0]) for c in session.execute.await_args_list]
    assert "FOR SHARE OF evaluation_experiment_runs" in parent
    assert "FROM agent_threads" in thread and "FOR UPDATE" in thread


@pytest.mark.parametrize("interruption", ["after_turn", "after_run", "before_commit", None])
async def test_submission_is_atomic_and_duplicate_keeps_original_pin(db, monkeypatch, interruption):
    db.context.user_id = str(db.actor)
    db.context.research_profile = None
    agent, version = uuid4(), uuid4()
    spec = {"spec_schema_version": 1}
    with db.engine.begin() as conn:
        conn.execute(db.tables[AgentThread].update().values(agent_id=agent))
        conn.execute(
            db.tables[AgentVersion]
            .insert()
            .values(
                workspace_id=db.workspace_id,
                agent_id=agent,
                id=version,
                spec_schema_version=1,
                resolved_spec=spec,
                resolved_spec_hash=canonical_json_hash(spec),
            )
        )
    monkeypatch.setattr(runtime_service, "parse_frozen_agent_spec", lambda *args, **kwargs: NS())
    policy = AsyncMock()
    policy.require_run_creation.return_value = False
    calls = []

    @asynccontextmanager
    async def factory():
        async with db.factory() as session:
            original_flush = session.flush

            async def flush():
                await original_flush()
                calls.append("flush")
                if interruption == "after_run" and len(calls) == 2:
                    raise RuntimeError("interrupted after Run insert")

            session.flush = flush
            if interruption == "before_commit":
                session.commit.side_effect = RuntimeError("interrupted before commit")
            yield session

    runtime = runtime_service.AgentRunService(factory, thread_protection=policy)
    runtime._resolve_effective_snapshots = AsyncMock(return_value=[])
    runtime._resolve_effective_wiki_publications = AsyncMock(return_value=[])
    if interruption == "after_turn":
        runtime.prepare_run = AsyncMock(side_effect=RuntimeError("interrupted after Turn insert"))
    service = ThreadService(factory, run_service=runtime, thread_protection=policy)
    args = dict(user_input="a question", client_token="same", agent_version_id=version)
    if interruption:
        with pytest.raises(RuntimeError, match="interrupted"):
            await service.open_submission(db.context, db.thread_id, **args)
        assert calls
        with db.engine.connect() as conn:
            for model in (ThreadTurn, AgentRun):
                assert not conn.execute(select(db.tables[model])).all()
        return

    turn, run = await service.open_submission(db.context, db.thread_id, **args)
    assert run is not None and run.thread_turn_id == turn.id and turn.agent_run_id == run.id
    args["agent_version_id"] = uuid4()
    replay, producer = await service.open_submission(db.context, db.thread_id, **args)
    assert producer is None and replay.id == turn.id and replay.agent_version_id == version
    with db.engine.connect() as conn:
        assert conn.execute(select(db.tables[ThreadTurn].c.agent_run_id)).scalar_one() == run.id
        assert conn.execute(select(db.tables[AgentRun].c.thread_turn_id)).scalar_one() == turn.id
    args["user_input"] = "different question"
    with pytest.raises(AgentHubError) as conflict:
        await service.open_submission(db.context, db.thread_id, **args)
    assert conflict.value.code == "THREAD_TURN_IDEMPOTENCY_CONFLICT"
