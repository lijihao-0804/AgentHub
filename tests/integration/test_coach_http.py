"""Real ASGI dependency chain and PostgreSQL, without a provider or browser."""

from uuid import uuid4

import pytest
from httpx import ASGITransport, AsyncClient

from apps.api.app import create_app
from packages.core.config.settings import Settings
from tests.integration.test_m4c_agent_runtime import _seed
from tests.integration.test_m5a_approval_runtime import (
    TEST_DATABASE_URL,
    db_factory,
    migrated_database,
)

__all__ = ["db_factory", "migrated_database"]
pytestmark = [
    pytest.mark.integration,
    pytest.mark.asyncio,
    pytest.mark.skipif(not TEST_DATABASE_URL, reason="isolated PostgreSQL required"),
]


class CoachTransport(ASGITransport):
    """ASGITransport does not run application shutdown on client exit."""

    async def aclose(self):
        try:
            await super().aclose()
        finally:
            service = getattr(self.app.state, "coach_run_service", None)
            if service is not None:
                await service.stream_registry.aclose()


async def coach_app(factory, monkeypatch):
    async with factory() as session:
        base = await _seed(session, label="coach-" + uuid4().hex)
    token = uuid4().hex
    for key, value in {
        "TOKEN": token,
        "LEARNING_KEY": uuid4().hex,
        "WORKSPACE_ID": base["workspace_id"],
        "ACTOR_ID": base["user"].id,
        "AGENT_ID": base["version"].agent_id,
    }.items():
        monkeypatch.setenv("AGENTHUB_COACH_" + key, str(value))
    app = create_app(Settings(testing=True))
    app.state.db_session_factory = factory
    headers = {"Authorization": "Bearer " + token, "X-Coach-Subject": str(uuid4())}
    return app, headers, base


async def test_conversation_owner_and_revocation(db_factory, monkeypatch):
    app, headers, base = await coach_app(db_factory, monkeypatch)
    other = {**headers, "X-Coach-Subject": str(uuid4())}
    path = f"/api/v1/coach/conversations/{uuid4()}"
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        assert (await client.put(path)).status_code == 401
        created = await client.put(path, headers=headers)
        assert created.status_code == 200, created.text
        assert (await client.put(path, headers=headers)).json() == created.json()
        assert (await client.put(path, headers=other)).status_code == 404
        assert (await client.delete(path, headers=other)).status_code == 404
        # The coach token cannot browse the workspace using standard routes.
        url = f"/api/v1/workspaces/{base['workspace_id']}/threads"
        assert (await client.get(url, headers=headers)).status_code == 404
        for _ in range(2):
            assert (await client.delete(path, headers=headers)).status_code == 204
        assert (await client.put(path, headers=headers)).status_code == 404
        assert (await client.put(path, headers=other)).status_code == 404
