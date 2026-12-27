"""Dedicated Coach planning over real ASGI and PostgreSQL, with no provider calls."""

import asyncio
import json
from copy import deepcopy
from types import SimpleNamespace
from uuid import uuid4

import pytest
import pytest_asyncio
from httpx import AsyncClient
from sqlalchemy import func, select, update

from apps.api.app import create_app
from packages.agent_runtime.models import AgentRun, AgentVersion
from packages.control_plane.models import OrganizationMembership, User, WorkspaceMembership
from packages.core.canonical.json_hash import canonical_json_hash
from packages.core.config.settings import Settings
from packages.model_gateway.contracts import ModelResponse, ModelUsage
from packages.model_gateway.run_budget_adapter import ModelAttemptBudgetError
from packages.threads.coach_models import CoachBinding
from packages.threads.models import AgentThread, ThreadTurn
from tests.integration.test_coach_http import (
    CoachTransport,
    coach_app,
    db_factory,
    migrated_database,
)
from tests.integration.test_m5a_approval_runtime import TEST_DATABASE_URL

__all__ = ["db_factory", "migrated_database"]
pytestmark = [
    pytest.mark.integration,
    pytest.mark.asyncio,
    pytest.mark.skipif(not TEST_DATABASE_URL, reason="isolated PostgreSQL required"),
]

PATH = "/api/v1/coach/intent/plan"
QUESTION = "请为星河工程师安排一次项目深挖模拟面试"
BODY = {"text": QUESTION, "model_consent": True}


def _plan(action, role=None, style=None, source=None):
    return {"action": action, "role": role, "style": style, "source": source}


INTERVIEW = _plan("interview", "星河工程师", "project")
CLARIFY = _plan("clarify")


async def _assert_no_execution(factory, workspace_id):
    async with factory() as session:
        for model in (AgentRun, AgentThread, ThreadTurn, CoachBinding):
            count = await session.scalar(
                select(func.count()).select_from(model).where(model.workspace_id == workspace_id)
            )
            assert count == 0, model.__tablename__


@pytest_asyncio.fixture
async def site(db_factory, monkeypatch):
    from apps.api.routes import coach_intent_plan

    app, headers, base = await coach_app(db_factory, monkeypatch)
    version = base["version"]
    monkeypatch.setenv("AGENTHUB_COACH_VERSION_ID", str(version.id))
    monkeypatch.setenv("AGENTHUB_COACH_SPEC_HASH", version.resolved_spec_hash)
    state = SimpleNamespace(
        base=base,
        headers=headers,
        entered=0,
        sends=[],
        before=None,
        after=None,
        output=json.dumps(INTERVIEW, ensure_ascii=False),
        failure=None,
    )

    async def generator(request):
        subject = request.headers["X-Coach-Subject"]

        async def generate_resolved(context, plan, request, *, before_provider_attempt):
            state.entered += 1
            if state.before:
                await state.before()
            await before_provider_attempt()
            state.sends.append((subject, context, plan, request))
            if state.after:
                await state.after()
            if state.failure:
                raise state.failure
            content = state.output[subject] if isinstance(state.output, dict) else state.output
            usage = (73, 19) if subject == headers["X-Coach-Subject"] else (55, 13)
            return ModelResponse(
                content=content,
                model=plan.primary.model,
                provider="fake",
                usage=ModelUsage(*usage, sum(usage)),
                provider_response_id="synthetic-private-id",
            )

        return SimpleNamespace(generate_resolved=generate_resolved)

    monkeypatch.setattr(coach_intent_plan, "get_citation_qa_generator", generator)
    async with AsyncClient(transport=CoachTransport(app=app), base_url="http://test") as client:
        state.client = client
        yield state
    await _assert_no_execution(db_factory, base["workspace_id"])


def _success(response, expected, usage=(73, 19)):
    assert response.status_code == 200, response.text
    assert response.json() == expected
    for header, count in zip(
        ("X-Intent-Input-Tokens", "X-Intent-Output-Tokens"), usage, strict=True
    ):
        if header in response.headers:
            assert response.headers.get_list(header) == [str(count)]
    assert "synthetic-private-id" not in response.text
    assert "X-AgentHub-Run-Id" not in response.headers
    assert "X-AgentHub-Turn-Id" not in response.headers


async def test_dedicated_boundary_and_required_subject(site):
    auth, subject = site.headers["Authorization"], site.headers["X-Coach-Subject"]
    for headers in (
        {},
        {"X-Coach-Subject": subject},
        {"Authorization": auth},
        {**site.headers, "Authorization": "Bearer " + uuid4().hex},
        {**site.headers, "X-Coach-Subject": "not-a-subject"},
        [*site.headers.items(), ("X-Coach-Subject", str(uuid4()))],
        {**site.headers, "Origin": "https://example.test"},
        {**site.headers, "Cookie": "synthetic=1"},
    ):
        denied = await site.client.post(PATH, headers=headers, json=BODY)
        assert denied.status_code in {400, 401, 403, 404, 422}
        assert QUESTION not in denied.text and subject not in denied.text
    for method, url in (
        ("POST", PATH + "?history=1"),
        ("GET", PATH),
        ("POST", PATH + "/"),
        ("POST", f"/api/v1/workspaces/{site.base['workspace_id']}/evaluation/intent-plan"),
    ):
        denied = await site.client.request(method, url, headers=site.headers, json=BODY)
        assert denied.status_code in {400, 404, 405, 422}
    assert site.entered == 0


async def test_generic_api_cannot_enable_planning_after_startup(site, db_factory, monkeypatch):
    # Restore the synthetic token only after constructing the non-Coach application.
    with monkeypatch.context() as patch:
        patch.delenv("AGENTHUB_COACH_TOKEN")
        app = create_app(Settings(testing=True))
        app.state.db_session_factory = db_factory
    assert app.state.dedicated_coach is False
    async with AsyncClient(transport=CoachTransport(app=app), base_url="http://test") as client:
        denied = await client.post(PATH, headers=site.headers, json=BODY)
        assert denied.status_code in {403, 404, 503}
    assert site.entered == 0


async def test_only_explicit_consent_and_one_visible_nonprivate_line(site):
    invalid = [
        {},
        {"text": QUESTION},
        {"model_consent": True},
        *({**BODY, "model_consent": value} for value in (False, 1, "true", None)),
        *(
            {**BODY, "text": value}
            for value in (
                None,
                4,
                [],
                "",
                "   ",
                "问" * 241,
                "先问\n再答",
                "甲\r乙",
                "甲\u2028乙",
                "\u200b",
                "contact@example.test",
                "password=synthetic-example",
            )
        ),
        *(
            {**BODY, key: value}
            for key, value in (
                ("subject_id", str(uuid4())),
                ("workspace_id", str(uuid4())),
                ("conversation_id", str(uuid4())),
                ("model_profile_id", str(uuid4())),
                ("history", [{"role": "user", "content": "synthetic-history"}]),
                ("learning_context", {}),
                ("role", "星河工程师"),
                ("action", "interview"),
            )
        ),
    ]
    for body in invalid:
        response = await site.client.post(PATH, headers=site.headers, json=body)
        assert response.status_code in {400, 422}
        assert all(
            value not in response.text
            for value in (
                QUESTION,
                "synthetic-history",
                "contact@example.test",
                "synthetic-example",
            )
        )
    assert site.entered == 0


async def test_concurrent_subjects_and_fresh_request_share_only_the_service_actor(site):
    first = site.headers["X-Coach-Subject"]
    second = str(uuid4())
    other = "请从站内知识库选择晨曦材料"
    material = _plan("materials", source="library")
    site.output = {first: json.dumps(INTERVIEW), second: json.dumps(material)}
    barrier = asyncio.Barrier(2)

    async def overlap():
        await asyncio.wait_for(barrier.wait(), timeout=10)

    site.after = overlap
    responses = await asyncio.gather(
        site.client.post(PATH, headers=site.headers, json=BODY),
        site.client.post(
            PATH, headers={**site.headers, "X-Coach-Subject": second}, json={**BODY, "text": other}
        ),
    )
    _success(responses[0], INTERVIEW)
    _success(responses[1], material, usage=(55, 13))
    site.after = None
    site.output = json.dumps(_plan("chat"))
    last = "只讲事务原理，不要开始面试"
    _success(
        await site.client.post(PATH, headers=site.headers, json={**BODY, "text": last}),
        _plan("chat"),
    )
    assert len(site.sends) == site.entered == 3
    assert sorted(row[0] for row in site.sends[:2]) == sorted((first, second))
    assert site.sends[-1][0] == first
    base = site.base
    for i, (subject, context, plan, request) in enumerate(site.sends):
        expected = last if i == 2 else QUESTION if subject == first else other
        assert context.user_id == str(base["user"].id)
        assert context.workspace_id == str(base["workspace_id"])
        assert context.permissions == {"agent_run", "workspace_read"}
        assert plan.primary.id == base["profile"].id
        assert plan.primary.workspace_id == base["workspace_id"]
        assert 0 < plan.primary.max_tokens <= 128
        assert 0 < plan.primary.timeout_seconds <= min(12, base["profile"].timeout_seconds)
        assert not plan.fallbacks and not request.tools
        assert plan.retry_policy.max_attempts == request.retry_policy.max_attempts == 1
        assert [m.role for m in request.messages] == ["system", "user"]
        assert request.messages[-1].content == expected
        assert all(
            value not in repr(request.messages)
            for value in (
                first,
                second,
                context.user_id,
                context.workspace_id,
                str(base["version"].id),
                *(text for text in (QUESTION, other, last) if text != expected),
            )
        )


async def test_four_key_receipts_and_input_boundaries(site):
    long_role = "星河" * 29 + "研发"
    for text, expected in (
        ("问", CLARIFY),
        ("讲" * 240, _plan("chat")),
        ("请开始一次综合模拟面试", _plan("interview", style="mixed")),
        ("请模拟云端运维岗位八股面试", _plan("interview", "云端运维", "fundamentals")),
        (f"模拟{long_role}岗位面试", _plan("interview", long_role)),
        ("我要打开语音面板", _plan("voice")),
        ("选择 PDF 简历", _plan("materials", source="pdf")),
        ("准备选择 GitHub 代码库", _plan("materials", source="github")),
        ("继续同类练习", _plan("practice")),
        ("复盘上次面试", _plan("review")),
    ):
        site.output = json.dumps(expected, ensure_ascii=False)
        before = len(site.sends)
        result = await site.client.post(PATH, headers=site.headers, json={**BODY, "text": text})
        _success(result, expected)
        assert len(site.sends) == before + 1
        assert site.sends[-1][-1].messages[-1].content == text


async def test_longer_frozen_timeout_is_capped_without_changing_publication(
    site, db_factory, monkeypatch
):
    # The normal fixture already has a stricter five-second timeout.
    original = site.base["version"]
    spec = deepcopy(original.resolved_spec)
    spec["model"]["timeout_seconds"] = 30
    version = AgentVersion(
        workspace_id=original.workspace_id,
        agent_id=original.agent_id,
        version_number=original.version_number + 1,
        spec_schema_version=original.spec_schema_version,
        resolved_spec=spec,
        resolved_spec_hash=canonical_json_hash(spec),
        created_by=original.created_by,
    )
    async with db_factory.begin() as session:
        session.add(version)
    monkeypatch.setenv("AGENTHUB_COACH_VERSION_ID", str(version.id))
    monkeypatch.setenv("AGENTHUB_COACH_SPEC_HASH", version.resolved_spec_hash)
    _success(await site.client.post(PATH, headers=site.headers, json=BODY), INTERVIEW)
    [(_, _, plan, request)] = site.sends
    assert 0 < plan.primary.timeout_seconds <= 12
    assert 0 < plan.primary.max_tokens <= 128
    assert (
        not plan.fallbacks
        and plan.retry_policy.max_attempts == request.retry_policy.max_attempts == 1
    )
    async with db_factory() as session:
        persisted = await session.get(AgentVersion, version.id)
        assert (
            persisted.resolved_spec == spec
            and persisted.resolved_spec_hash == canonical_json_hash(spec)
        )


async def test_invalid_model_output_cannot_invent_a_role_or_trigger_an_action(site):
    for value in (
        "untrusted-prose",
        "[]",
        '{"action":"interview"}',
        _plan("interview", "从未提及的岗位", "project"),
        _plan("interview", "星河工程师\n另一行"),
        _plan("interview", "岗" * 61),
        _plan("interview", 123),
        _plan("interview", style="unknown"),
        _plan("materials", source="external"),
        _plan("practice", source="github"),
        _plan("review", style="mixed"),
        _plan("chat", role="星河工程师"),
        _plan("execute"),
        {**INTERVIEW, "history": "synthetic-history"},
    ):
        site.output = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
        before = len(site.sends)
        response = await site.client.post(PATH, headers=site.headers, json=BODY)
        assert len(site.sends) == before + 1
        if response.status_code == 200:
            _success(response, CLARIFY)
        else:
            assert response.status_code in {400, 409, 422, 502, 503}
            assert "error" in response.json()
        assert not any(
            s in response.text
            for s in (
                "从未提及的岗位",
                "untrusted-prose",
                "synthetic-history",
                "星河工程师",
            )
        )


async def test_missing_or_mismatched_publication_never_dispatches(site, monkeypatch):
    for name, value in (
        ("VERSION_ID", None),
        ("SPEC_HASH", None),
        ("SPEC_HASH", "0" * 64),
        ("VERSION_ID", str(uuid4())),
    ):
        with monkeypatch.context() as patch:
            if value is None:
                patch.delenv("AGENTHUB_COACH_" + name)
            else:
                patch.setenv("AGENTHUB_COACH_" + name, value)
            denied = await site.client.post(PATH, headers=site.headers, json=BODY)
            assert denied.status_code in {403, 404, 409, 503}
            assert QUESTION not in denied.text
    assert not site.sends


@pytest.mark.parametrize("phase", ["before", "after"])
@pytest.mark.parametrize("change", ["deactivate", "viewer"])
async def test_recheck_service_access_before_send_and_delivery(site, db_factory, phase, change):
    actor = site.base["user"].id
    org = site.base["organization_id"]
    changed = False

    async def revoke():
        nonlocal changed
        async with db_factory.begin() as session:
            if change == "deactivate":
                await session.execute(update(User).where(User.id == actor).values(is_active=False))
            else:
                await session.execute(
                    update(OrganizationMembership)
                    .where(
                        OrganizationMembership.user_id == actor,
                        OrganizationMembership.organization_id == org,
                    )
                    .values(role="MEMBER")
                )
                session.add(
                    WorkspaceMembership(
                        user_id=actor,
                        organization_id=org,
                        workspace_id=site.base["workspace_id"],
                        role="VIEWER",
                    )
                )
        changed = True

    setattr(site, phase, revoke)
    denied = await site.client.post(PATH, headers=site.headers, json=BODY)
    assert changed and site.entered == 1
    assert len(site.sends) == int(phase == "after")
    assert denied.status_code in {401, 403, 404}
    assert "星河工程师" not in denied.text
    assert "X-Intent-Input-Tokens" not in denied.headers
    assert "X-Intent-Output-Tokens" not in denied.headers
    again = await site.client.post(PATH, headers=site.headers, json=BODY)
    assert again.status_code in {401, 403, 404} and site.entered == 1


async def test_uncertain_dispatch_does_not_retry_or_disclose_diagnostics(site):
    site.failure = ModelAttemptBudgetError("UNKNOWN_OUTCOME", "private-receipt-marker")
    failed = await site.client.post(PATH, headers=site.headers, json=BODY)
    assert len(site.sends) == site.entered == 1
    assert failed.status_code in {409, 502, 503}
    assert "private-receipt-marker" not in failed.text and QUESTION not in failed.text
    assert "retry-after" not in failed.headers
