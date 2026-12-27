"""Regression tests for the Wiki review. No network or persistent database."""

import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import UUID, uuid4

import pytest
from sqlalchemy import select, update
from sqlalchemy.dialects import postgresql

from apps.api.routes import wiki as route
from apps.worker.tasks import wiki as worker
from packages.agent_runtime.context.default_history import DEFAULT_SOURCES, seal_sources
from packages.core.errors.exceptions import AgentHubError
from packages.knowledge.snapshots import KnowledgeSnapshotService
from packages.threads.context import SqlAlchemyThreadContextProvider
from packages.wiki.answer import _has_uncited_sentence
from packages.wiki.compiler import GatewayWikiCompiler
from packages.wiki.models import WikiCompilation
from packages.wiki.service import WikiService, _provider_routes, claim_job, validate_extraction
from tests.unit.test_arch_context_authorization import _case
from tests.unit.test_g6_model_service_errors import compilation
from tests.unit.test_review_history_rag_projection import _legacy, _stored
from tests.unit.test_wiki_compiler import FakeGateway, _chunk, _context, _plan, _proposal, _response

__all__ = ["compilation"]

pytestmark = pytest.mark.asyncio


async def test_revision_cache_accepts_many_chunks_without_weakening_single_call():
    chunks = [_chunk(str(i)) for i in range(3)]
    responses = [
        _response(*[_proposal(str(i), topic=f"claim {j}") for j in range(n)])
        for i, n in enumerate((100, 100, 1))
    ]
    compiler = GatewayWikiCompiler(FakeGateway(*responses), _plan())
    payload, _ = await compiler.extract(_context(), chunks)
    assert len(validate_extraction(payload, chunks)) == 201
    payload["claims"].append(payload["claims"][0])
    with pytest.raises(AgentHubError) as exc:
        validate_extraction(payload, chunks)
    assert (exc.value.code, exc.value.status_code) == ("WIKI_INVALID_PROPOSAL", 422)


async def test_abbreviations_do_not_skip_sentence_coverage():
    assert not _has_uncited_sentence("Dr. Smith listed examples, e.g. audits [1].")
    assert _has_uncited_sentence("Dr. Smith mentioned audits [1]. They ended in May.")
    assert _has_uncited_sentence("No citation. Dr. Smith agreed [1].")


@pytest.mark.parametrize("credential", [None, SimpleNamespace(enabled=False)])
async def test_missing_or_disabled_route_is_a_business_error(credential):
    session = AsyncMock()
    session.scalar.return_value = credential
    with pytest.raises(AgentHubError) as exc:
        await _provider_routes(session, uuid4(), _plan())
    assert exc.value.code == "WIKI_MODEL_UNAVAILABLE"


@pytest.mark.parametrize(
    ("status", "revoked", "allowed"),
    [
        ("RETIRED", False, True),
        ("RETIRED", True, False),
        ("DELETED", False, False),
    ],
)
async def test_prior_run_read_with_same_verified_pin(monkeypatch, status, revoked, allowed):
    graph, _, _, _, session, _ = _case()
    graph.context.permissions.add("knowledge_run")
    payload, binding = _legacy()
    graph.run.effective_knowledge_snapshots = [dict(binding)]
    turn, run = _stored(payload, binding, {})
    ref = payload["data"]["evidence_refs"][0]
    run.thread_history_transcript = None
    run.thread_history_evidence_registry = seal_sources(
        run, turn.id, turn.user_input, {DEFAULT_SOURCES: {"refs": [ref]}}
    )
    graph.service.thread_context_provider = SqlAlchemyThreadContextProvider(
        graph.service.session_factory
    )
    key = tuple(UUID(ref[k]) for k in ("knowledge_base_id", "snapshot_id", "document_revision_id"))
    session.execute.side_effect = [
        [(turn, run)],
        [(*key, ref["chunk_id"], uuid4(), "source", status, revoked, {})],
    ]
    session.scalar.return_value = graph.run.id
    monkeypatch.setattr(
        KnowledgeSnapshotService,
        "resolve_snapshot",
        AsyncMock(return_value=SimpleNamespace(content_hash="a" * 64)),
    )
    result = await graph._authorized_source_ids(
        [run.id], workspace_id=graph.run.workspace_id, dependencies={}
    )
    assert (run.id in result) == allowed


async def test_query_releases_each_connection_and_rechecks_after_io(monkeypatch):
    events = []
    session = SimpleNamespace(rollback=AsyncMock(side_effect=lambda: events.append("release")))
    context = _context()
    settings = SimpleNamespace(
        knowledge_rrf_k=20, knowledge_superseded_rank_penalty=0, knowledge_min_rerank_score=0
    )
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(settings=settings)))
    factory = object()

    class Retriever:
        def __init__(self, **options):
            assert options["session_factory"] is factory and "session" not in options

        async def retrieve(self, *args):
            events.append("retrieve")
            return {}

    async def query(*args, raw_retriever, **kwargs):
        return await raw_retriever.retrieve(context, "query")

    async def answer(gateway, plan, context, *args):
        return await gateway.generate_resolved(context, plan, "question")

    async def prepare(*args, **kwargs):
        events.append("prepare")
        return SimpleNamespace(
            generate_resolved=AsyncMock(side_effect=lambda *a: events.append("generate"))
        )

    async def check(*args, **kwargs):
        events.append("recheck")
        if events.count("recheck") == 2:
            raise AgentHubError("WIKI_SOURCE_REVOKED", "Withdrawn.", 409)

    monkeypatch.setattr("packages.wiki.query.query_wiki", query)
    monkeypatch.setattr("packages.wiki.answer.answer_from_evidence", answer)
    monkeypatch.setattr(route, "get_db_session_factory", lambda request: factory)
    monkeypatch.setattr(route, "HybridKnowledgeRetriever", Retriever)
    monkeypatch.setattr(route, "get_retrieval_components", AsyncMock(return_value=Mock()))
    monkeypatch.setattr(route, "resolve_model_plan", AsyncMock(return_value=_plan()))
    monkeypatch.setattr(
        route.TenantService,
        "get_workspace_access",
        AsyncMock(return_value=SimpleNamespace(context=context)),
    )
    monkeypatch.setattr(WikiService, "validate_binding", check)
    payload = route.WikiQueryRequest(
        query="query", source_snapshot_id=uuid4(), model_profile_id=uuid4()
    )
    with pytest.raises(AgentHubError) as exc:
        await route.query(
            uuid4(),
            uuid4(),
            uuid4(),
            payload,
            request,
            context,
            session,
            SimpleNamespace(prepare_resolved=prepare),
        )
    assert exc.value.code == "WIKI_SOURCE_REVOKED"
    assert events == ["release", "retrieve", "recheck", "prepare", "release", "generate", "recheck"]


async def _change(factory, **values):
    async with factory() as session:
        await session.execute(update(WikiCompilation).values(**values))
        await session.commit()


async def test_bounded_retry_respects_not_before_and_attempt_limit(compilation):
    factory, context, row = compilation
    for attempt in (1, 2, 3):
        async with factory() as session:
            claimed = await claim_job(session, row.id)
        assert claimed.attempt_count == attempt
        failure = AgentHubError("MODEL_RATE_LIMITED", "Rate limited.", 503)
        before = datetime.now(UTC)
        result = await worker._record_failure(factory, row.id, claimed.lease_token, failure)
        async with factory() as session:
            stored = await WikiService().get(session, context, row.knowledge_base_id, row.id)
            if attempt == 3:
                assert result == "failed" and stored.status == "FAILED"
                assert stored.lease_expires_at is None
                break
            assert result == "retrying" and stored.status == "PENDING"
            assert stored.lease_expires_at.replace(tzinfo=UTC) >= before + timedelta(
                seconds=60 * attempt
            )
            assert await claim_job(session, row.id) is None
        await _change(factory, lease_expires_at=before - timedelta(seconds=1))


async def test_abandoned_send_cannot_be_reclaimed_or_scheduled(monkeypatch, compilation):
    factory, context, row = compilation
    enqueue = Mock()
    monkeypatch.setattr(worker.compile_wiki, "apply_async", enqueue)
    async with factory() as session:
        claimed = await claim_job(session, row.id)
    await worker._dispatch_state(factory, row.id, claimed.lease_token, pending=True)
    await _change(factory, lease_expires_at=datetime.now(UTC) - timedelta(minutes=2))
    async with factory() as session:
        assert await claim_job(session, row.id) is None
    assert await worker.reconcile(settings=Mock(), session_factory=factory) == 0
    enqueue.assert_not_called()
    async with factory() as session:
        stored = await session.scalar(select(WikiCompilation))
        assert (stored.status, stored.error_code) == ("FAILED", "UNKNOWN_OUTCOME")
        with pytest.raises(AgentHubError) as exc:
            await WikiService().retry(session, context, row.knowledge_base_id, row.id)
        assert exc.value.code == "UNKNOWN_OUTCOME"


async def test_reconcile_has_grace_skip_locked_and_cooldown(monkeypatch, compilation):
    factory, _, row = compilation
    enqueue = Mock()
    monkeypatch.setattr(worker.compile_wiki, "apply_async", enqueue)
    now = datetime.now(UTC)
    sql = str(worker._due_jobs(now).compile(dialect=postgresql.dialect()))
    assert "FOR UPDATE SKIP LOCKED" in sql and "compiler_spec" not in sql
    assert worker.celery_app.conf.beat_schedule["reconcile-wiki"]["options"]["expires"] == 60
    options = dict(settings=Mock(), session_factory=factory)
    await _change(factory, created_at=now)
    assert await worker.reconcile(**options) == 0
    await _change(
        factory,
        created_at=now - timedelta(minutes=2),
        status="PROCESSING",
        lease_expires_at=now - timedelta(seconds=2),
    )
    assert await worker.reconcile(**options) == 0
    await _change(factory, lease_expires_at=now - timedelta(minutes=2))
    assert await worker.reconcile(**options) == 1
    assert await worker.reconcile(**options) == 0
    enqueue.assert_called_once_with(args=(str(row.id),), expires=60)


@pytest.mark.parametrize("raises", [True, False])
async def test_heartbeat_stops_work_on_lost_or_inconclusive_lease(monkeypatch, compilation, raises):
    factory, context, row = compilation
    started = asyncio.Event()
    stopped = asyncio.Event()

    async def execute(*args):
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            stopped.set()

    async def renew(*args):
        await started.wait()
        if raises:
            raise RuntimeError("connection lost")
        return False

    monkeypatch.setattr(worker, "RENEW_SECONDS", 0)
    monkeypatch.setattr(worker, "execute_job", execute)
    monkeypatch.setattr(worker, "renew_job", renew)
    monkeypatch.setattr(
        worker.TenantService,
        "get_workspace_access",
        AsyncMock(return_value=SimpleNamespace(context=context)),
    )
    result = await asyncio.wait_for(
        worker.run_wiki_job(str(row.id), settings=Mock(), session_factory=factory), 3
    )
    assert result == "stale" and stopped.is_set()
