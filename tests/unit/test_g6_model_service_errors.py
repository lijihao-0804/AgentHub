"""Exercise the three business boundaries without a provider or HTTP server."""

from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
from sqlalchemy import JSON, Column, MetaData, Table, create_engine
from sqlalchemy.dialects import postgresql
from sqlalchemy.orm import Session

from apps.worker.tasks import wiki
from packages.core.errors.exceptions import AgentHubError
from packages.model_gateway.contracts import ModelResponse
from packages.model_gateway.errors import ModelGatewayError, ModelGatewayErrorCode
from packages.model_gateway.run_budget_adapter import ModelAttemptBudgetError
from packages.wiki.answer import answer_from_evidence
from packages.wiki.compiler import compiler_manifest_hash
from packages.wiki.conflict_review import review_conflicts
from packages.wiki.contracts import freeze_plan
from packages.wiki.models import WikiCompilation
from packages.wiki.service import WikiService
from tests.unit import test_knowledge_m3e_citation_qa as citation
from tests.unit import test_wiki_answer as answer
from tests.unit import test_wiki_conflict_review as review

pytestmark = pytest.mark.asyncio
PRIVATE = "private-token-raw-evidence"


async def _citation(gateway):
    session = citation._FakeSession(chunks=1)
    return await citation._answer(citation._service(session, gateway), session, gateway)


async def _wiki(gateway):
    return await answer_from_evidence(
        gateway, answer._plan(), answer._context(), "retention?", answer._retrieval()
    )


async def _conflicts(gateway):
    return await review_conflicts(
        gateway, review._plan(), review._context(), [review._claim("seven"), review._claim("nine")]
    )


@pytest.mark.parametrize("invoke", [_citation, _wiki, _conflicts])
@pytest.mark.parametrize(
    ("failure", "expected", "status", "headers"),
    [
        ("RATE_LIMITED", "RATE_LIMITED", 429, {"Retry-After": "1"}),
        ("WORKSPACE_COST_LIMIT", "WORKSPACE_COST_LIMIT", 429, None),
        ("UNKNOWN_OUTCOME", "UNKNOWN_OUTCOME", 409, None),
        ("WORKSPACE_QUOTA_UNAVAILABLE", "WORKSPACE_QUOTA_UNAVAILABLE", 503, None),
        (PRIVATE, "WORKSPACE_QUOTA_UNAVAILABLE", 503, None),
        ("provider", "MODEL_PROVIDER_UNAVAILABLE", 503, None),
        ("unexpected", "MODEL_PROVIDER_UNAVAILABLE", 503, None),
    ],
)
async def test_service_preserves_safe_diagnosis_and_never_replays(
    invoke, failure, expected, status, headers
):
    if failure == "provider":
        error = ModelGatewayError(
            ModelGatewayErrorCode.MODEL_PROVIDER_UNAVAILABLE,
            message=PRIVATE,
            retryable=True,
            retry_after_seconds=15,
        )
    elif failure == "unexpected":
        error = RuntimeError(PRIVATE)
    else:
        error = ModelAttemptBudgetError(failure, PRIVATE)
    gateway = SimpleNamespace(generate_resolved=AsyncMock(side_effect=error))
    with pytest.raises(AgentHubError) as raised:
        await invoke(gateway)
    public = raised.value
    assert (public.code, public.status_code, public.headers) == (expected, status, headers)
    assert PRIVATE not in repr(vars(public))
    assert public.__suppress_context__
    gateway.generate_resolved.assert_awaited_once()


async def test_unknown_on_citation_correction_stops_the_loop():
    invalid = ModelResponse(
        '{"answer":"Supported [3]","citation_ids":[3],"insufficient_evidence":false}',
        provider="fake",
        model="fake-model",
    )
    gateway = SimpleNamespace(
        generate_resolved=AsyncMock(
            side_effect=[invalid, ModelAttemptBudgetError("UNKNOWN_OUTCOME", PRIVATE)]
        )
    )
    with pytest.raises(AgentHubError) as raised:
        await _citation(gateway)
    assert raised.value.code == "UNKNOWN_OUTCOME"
    assert gateway.generate_resolved.await_count == 2


@pytest.fixture
def compilation():
    engine = create_engine("sqlite://")
    # Adapt only this local table's DDL. Production ORM statements run unchanged.
    Table(
        WikiCompilation.__tablename__,
        MetaData(),
        *(
            Column(
                c.name,
                JSON if isinstance(c.type, postgresql.JSONB) else c.type,
                primary_key=c.primary_key,
            )
            for c in WikiCompilation.__table__.columns
        ),
    ).create(engine)
    plan = review._plan()
    row = WikiCompilation(
        id=uuid4(),
        workspace_id=plan.primary.workspace_id,
        knowledge_base_id=uuid4(),
        source_snapshot_id=uuid4(),
        source_snapshot_hash="a" * 64,
        identity_hash="b" * 64,
        requested_by=str(uuid4()),
        compiler_spec={
            "plan": freeze_plan(plan),
            "output_mode": "JSON_SCHEMA",
            "manifest_hash": compiler_manifest_hash(),
        },
    )
    with Session(engine, expire_on_commit=False) as db:
        db.add(row)
        db.commit()
    context = SimpleNamespace(
        workspace_id=str(row.workspace_id),
        user_id=row.requested_by,
        permissions={"knowledge_run", "knowledge_edit"},
    )

    @asynccontextmanager
    async def factory():
        with Session(engine, expire_on_commit=False) as db:
            yield SimpleNamespace(
                **{
                    method: AsyncMock(wraps=getattr(db, method))
                    for method in ("execute", "scalar", "scalars", "commit")
                }
            )

    yield factory, context, row
    engine.dispose()


async def test_worker_persists_unknown_and_blocks_replay(monkeypatch, compilation):
    factory, context, row = compilation
    gateway = SimpleNamespace(
        generate_resolved=AsyncMock(side_effect=ModelAttemptBudgetError("UNKNOWN_OUTCOME", PRIVATE))
    )

    async def review_stage(factory, context, job_id, token, compiler):
        compiler.gateway = gateway
        return await compiler.review(context, [review._claim("seven"), review._claim("nine")])

    monkeypatch.setattr(wiki, "execute_job", review_stage)
    monkeypatch.setattr(
        wiki.TenantService,
        "get_workspace_access",
        AsyncMock(return_value=SimpleNamespace(context=context)),
    )
    enqueue = Mock()
    monkeypatch.setattr(wiki.compile_wiki, "delay", enqueue)
    options = dict(settings=SimpleNamespace(), session_factory=factory)
    assert await wiki.run_wiki_job(str(row.id), **options) == "failed"
    async with factory() as session:
        stored = await WikiService().get(session, context, row.knowledge_base_id, row.id)
        assert (stored.status, stored.error_code, stored.attempt_count) == (
            "FAILED",
            "UNKNOWN_OUTCOME",
            1,
        )
        assert stored.lease_token is None and PRIVATE not in repr(stored.telemetry)
        with pytest.raises(AgentHubError) as raised:
            await WikiService().retry(session, context, row.knowledge_base_id, row.id)
        assert (raised.value.code, raised.value.status_code) == ("UNKNOWN_OUTCOME", 409)
        statement = session.scalar.await_args.args[0]
        assert str(statement.compile(dialect=postgresql.dialect())).endswith("FOR UPDATE")
        session.execute.assert_not_awaited()
        session.commit.assert_not_awaited()
    assert await wiki.reconcile(**options) == 0
    assert await wiki.run_wiki_job(str(row.id), **options) == "not_claimed"
    enqueue.assert_not_called()
    gateway.generate_resolved.assert_awaited_once()


@pytest.mark.parametrize("code", [None, "MODEL_PROVIDER_UNAVAILABLE"])
async def test_confirmed_failure_can_still_retry(monkeypatch, compilation, code):
    factory, context, row = compilation
    monkeypatch.setattr("packages.wiki.service._audit", Mock())
    async with factory() as session:
        stored = await WikiService().get(session, context, row.knowledge_base_id, row.id)
        stored.status, stored.error_code = "FAILED", code
        await session.commit()
        await WikiService().retry(session, context, row.knowledge_base_id, row.id)
    async with factory() as session:
        stored = await WikiService().get(session, context, row.knowledge_base_id, row.id)
        assert stored.status == "PENDING" and stored.error_code is None
