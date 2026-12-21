"""G6: exercise the public QA routes and asynchronous Wiki review failure surface."""

from contextlib import nullcontext
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from httpx import ASGITransport, AsyncClient

from apps.api.app import create_app
from apps.api.routes import citation_qa, wiki
from apps.worker.tasks import wiki as jobs
from packages.core.canonical.json_hash import canonical_json_hash
from packages.core.config.settings import Settings
from packages.core.errors.exceptions import AgentHubError
from packages.model_gateway.contracts import ResolvedModelExecutionPlan, RetryPolicy
from packages.model_gateway.errors import ModelGatewayError, ModelGatewayErrorCode
from packages.wiki.compiler import compiler_manifest_hash
from packages.wiki.conflict_review import review_manifest
from packages.wiki.contracts import freeze_plan
from packages.wiki.models import WikiCompilation
from tests.unit import test_knowledge_m3e_citation_qa as qa
from tests.unit.test_plat04_quota import configured
from tests.unit.test_wiki_answer import _retrieval
from tests.unit.test_wiki_conflict_review import _claim

pytestmark = pytest.mark.asyncio
SECRET = "G6-private-provider-credential-7bd43"
PROVIDER = "MODEL_PROVIDER_UNAVAILABLE"
CASES = [
    ("RATE_LIMITED", 429, "1"),
    ("WORKSPACE_COST_LIMIT", 429, None),
    ("UNKNOWN_OUTCOME", 409, None),
    (PROVIDER, 503, None),
]


@pytest.fixture
def scenario(code):
    gateway, _, _, redis, bound = configured()
    credential = next(iter(gateway.repository.credentials.values()))
    credential.secret = SECRET
    db = qa._FakeSession(evidence_text=SECRET)
    credential.workspace_id = db.workspace_id
    context = qa._context(db, frozenset({"knowledge_run", "knowledge_edit"}))
    primary = replace(
        qa._profile(context_tokens=16384, max_tokens=200, workspace_id=db.workspace_id),
        provider=credential.provider,
        provider_credential_id=credential.id,
    )
    plan = ResolvedModelExecutionPlan(primary=primary, retry_policy=RetryPolicy(max_attempts=2))
    redis.eval.return_value = {"RATE_LIMITED": 2, "WORKSPACE_COST_LIMIT": 3}.get(code, 0)
    gateway.adapter.complete = AsyncMock(side_effect=TimeoutError(SECRET))
    gateway.prepare_resolved = AsyncMock(wraps=gateway.prepare_resolved)
    if code == PROVIDER:
        # With quota enabled, a lost provider reply intentionally becomes UNKNOWN_OUTCOME.
        gateway.workspace_quota = None
        gateway.adapter.complete.side_effect = ModelGatewayError(
            ModelGatewayErrorCode.MODEL_PROVIDER_UNAVAILABLE, message=SECRET
        )
    app = create_app(Settings(testing=True))
    app.state.db_session_factory = lambda: nullcontext(db)
    app.dependency_overrides.update(
        {
            citation_qa.get_query_workspace_context: lambda: context,
            citation_qa.get_citation_qa_generator: lambda: gateway,
            citation_qa.get_citation_qa_model_plan_resolver: lambda: qa._resolver_for(plan),
            citation_qa.get_retrieval_components: lambda: (
                qa._service(db, gateway).retrieval_components
            ),
            wiki.get_workspace_context: lambda: context,
            wiki.get_db_session: lambda: db,
            wiki.get_model_gateway: lambda: gateway,
        }
    )
    compilation_id = uuid4()
    path = (
        f"/api/v1/workspaces/{db.workspace_id}/knowledge-bases/{db.knowledge_base_id}"
        f"/wiki/compilations/{compilation_id}"
    )
    yield SimpleNamespace(
        app=app,
        db=db,
        gateway=gateway,
        plan=plan,
        context=context,
        path=path,
        compilation_id=compilation_id,
        client=AsyncClient(transport=ASGITransport(app=app), base_url="http://test"),
    )
    gateway.prepare_resolved.assert_awaited_once()
    assert bound.await_count == redis.eval.await_count == int(code != PROVIDER)
    assert gateway.adapter.complete.await_count == int(code in {"UNKNOWN_OUTCOME", PROVIDER})


def _safe_response(response, caplog):
    assert SECRET not in response.text
    assert SECRET not in str(response.headers)
    assert SECRET not in caplog.text


@pytest.mark.parametrize("code,status,retry", CASES)
@pytest.mark.parametrize("route", ["citation", "wiki"])
async def test_qa_quota_http(scenario, code, status, retry, route, monkeypatch, caplog):
    s = scenario
    body = {"query": "What does the handbook say?", "model_profile_id": str(s.plan.primary.id)}
    if route == "citation":
        path = "/api/v1/knowledge/query"
        body.update(
            workspace_id=str(s.db.workspace_id),
            knowledge_base_id=str(s.db.knowledge_base_id),
            knowledge_snapshot_id=str(s.db.snapshot_id),
        )
    else:
        path = s.path + "/query"
        body.update(source_snapshot_id=str(s.db.snapshot_id))
        monkeypatch.setattr("packages.wiki.query.query_wiki", AsyncMock(return_value=_retrieval()))
        monkeypatch.setattr(wiki, "resolve_model_plan", AsyncMock(return_value=s.plan))
    async with s.client as client:
        response = await client.post(path, json=body)
    _safe_response(response, caplog)
    assert response.status_code == status, response.text
    assert response.headers.get("Retry-After") == retry
    error = response.json()["error"]
    assert set(error) == {"code", "message", "request_id"}
    assert error["code"] == code
    assert error["request_id"] == response.headers["X-Request-ID"]


@pytest.mark.parametrize("code,status,retry", CASES)
async def test_review_worker_error_and_compilation_detail(
    scenario, code, status, retry, monkeypatch, caplog
):
    # Conflict review runs in the compiler, not in the HTTP submission transaction.
    s = scenario
    row = WikiCompilation(
        id=s.compilation_id,
        workspace_id=s.db.workspace_id,
        knowledge_base_id=s.db.knowledge_base_id,
        source_snapshot_id=s.db.snapshot_id,
        requested_by=s.context.user_id,
        status="PROCESSING",
        lease_token="lease",
        attempt_count=1,
        telemetry={},
        compiler_spec={
            "plan": freeze_plan(s.plan),
            "manifest_hash": compiler_manifest_hash(),
            "output_mode": "PROMPT_JSON",
            "review_manifest": review_manifest(),
            "review_manifest_hash": canonical_json_hash(review_manifest()),
            "provider_routes": {str(s.plan.primary.provider_credential_id): SECRET},
        },
    )
    errors = []

    async def review_only(factory, context, job_id, token, compiler):
        try:
            await compiler.review(context, [_claim("seven"), _claim("five")])
        except AgentHubError as exc:
            errors.append(exc)
            raise

    db = AsyncMock()
    db.scalar.side_effect = [SimpleNamespace(base_url=SECRET), {}]
    monkeypatch.setattr(jobs, "claim_job", AsyncMock(return_value=row))
    monkeypatch.setattr(jobs, "renew_job", AsyncMock(return_value=True))
    monkeypatch.setattr(jobs, "execute_job", review_only)
    monkeypatch.setattr(jobs, "SqlAlchemyModelGateway", lambda *a, **kw: s.gateway)
    monkeypatch.setattr(jobs.WikiService, "sources", AsyncMock())
    monkeypatch.setattr(
        jobs.TenantService,
        "get_workspace_access",
        AsyncMock(return_value=SimpleNamespace(context=s.context)),
    )
    assert (
        await jobs.run_wiki_job(
            str(row.id), settings=s.app.state.settings, session_factory=lambda: nullcontext(db)
        )
        == "failed"
    )
    [error] = errors
    assert (error.code, error.status_code) == (code, status)
    assert (error.headers or {}).get("Retry-After") == retry
    assert SECRET not in error.message
    db.execute.assert_awaited_once()
    db.commit.assert_awaited_once()
    update = db.execute.await_args.args[0].compile().params
    for field in ("status", "error_code", "telemetry"):
        setattr(row, field, update[field])
    s.db.scalar = AsyncMock(return_value=row)
    async with s.client as client:
        response = await client.get(s.path)
    _safe_response(response, caplog)
    assert response.status_code == 200
    assert "Retry-After" not in response.headers
    assert response.json()["status"] == "FAILED"
    assert response.json()["error_code"] == code
