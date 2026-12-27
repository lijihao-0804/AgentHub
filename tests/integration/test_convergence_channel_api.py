"""Workspace-scoped online coverage on two ASGI surfaces, no paid model."""

from uuid import uuid4

import httpx

from apps.api import online_coverage as endpoint
from apps.api.app import create_app
from packages.control_plane.models import User
from packages.core.config.settings import Settings
from packages.evaluation.online import OnlineEvaluationService
from packages.threads.models import AgentThread
from tests.integration.test_coach_chat import (
    _submit,
    chat,
    db_factory,
    migrated_database,
    pytestmark,
)
from tests.support.team8_auth import session_token

__all__ = ["chat", "db_factory", "migrated_database", "pytestmark"]


async def test_coverage_control_plane_scope_and_revocation(chat, db_factory, monkeypatch):
    coach, path, thread, gateway, ws = chat
    secret = "synthetic-" + uuid4().hex
    await _submit(coach, path, dict(input_text=secret, client_token=uuid4().hex))
    uri = "evaluation/online-coverage"
    prefix = f"/api/v1/workspaces/{ws}/"
    assert (await coach.get(prefix + uri)).status_code == 404
    async with db_factory() as session:
        actor = (await session.get(AgentThread, thread)).created_by
        policy = await OnlineEvaluationService(session).create_policy(
            workspace_id=ws,
            created_by=actor,
            salt="offline",
            name="checks",
            status="PUBLISHED",
            sample_rate_bps=10000,
        )
        await session.commit()
    with monkeypatch.context() as env:
        env.delenv("AGENTHUB_COACH_TOKEN")
        settings = Settings(testing=True)
        app = create_app(settings)
    app.state.db_session_factory = db_factory
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://test" + prefix,
    ) as client:
        assert (await client.get(uri)).status_code == 401
        client.headers.update(
            {"Authorization": "Bearer " + await session_token(db_factory, actor, settings)}
        )
        response = await client.get(uri)
        assert response.status_code == 200, response.status_code
        assert "no-store" in response.headers["Cache-Control"]
        body = response.json()
        assert body["ordinary"] is None
        assert body["coach"]["eligible"] == body["coach"]["judgeable"] == 1
        assert body["voice"]["eligible"] == 0 and body["ui"]["browser_rendered"] is None
        for token in (secret, str(actor), str(thread), str(ws), str(policy.id)):
            assert token not in response.text
        assert (await client.get(f"/api/v1/workspaces/{uuid4()}/{uri}")).status_code in (403, 404)
        assert (await client.get(uri, params={"policy_id": uuid4().hex})).status_code == 404
        for extra in ("?hours=24&hours=24", "?actor=x", "?hours=720"):
            assert (await client.get(uri + extra)).status_code == 422
        assert (await coach.delete(path)).status_code == 204
        response = await client.get(uri, params={"policy_id": str(policy.id), "hours": "168"})
        assert response.status_code == 200
        after = response.json()
        assert after["ordinary"]["eligible"] == 0
        assert after["coach"]["revoked"] == 1 and after["coach"]["eligible"] == 0

        original = endpoint.ui_channels

        async def changed(*args, **kwargs):
            value = await original(*args, **kwargs)
            async with db_factory.begin() as transaction:
                member = await transaction.get(User, actor)
                member.is_active = False
            return value

        monkeypatch.setattr(endpoint, "ui_channels", changed)
        denied = await client.get(uri)
        assert denied.status_code in (401, 403) and "judgeable" not in denied.text
        assert len(gateway.requests) == 1
