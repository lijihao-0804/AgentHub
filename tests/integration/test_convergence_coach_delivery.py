"""Two independent Coach ASGI instances, one isolated PostgreSQL, scripted model."""

import asyncio
from uuid import UUID, uuid4

import pytest
from httpx import ASGITransport, AsyncClient, Headers

from apps.api.app import create_app
from packages.core.config.settings import Settings
from tests.integration.test_coach_chat import (
    ANSWERS,
    TEST_DATABASE_URL,
    _events,
    _submit,
    chat,
    db_factory,
    migrated_database,
)

__all__ = ["chat", "db_factory", "migrated_database"]
pytestmark = [
    pytest.mark.integration,
    pytest.mark.asyncio,
    pytest.mark.skipif(not TEST_DATABASE_URL, reason="isolated PostgreSQL required"),
]


async def _seed_turn(client, path, body):
    app = client._transport.app
    started = False

    async def seed(scope, receive, send):
        run_id = None

        async def handoff(message):
            nonlocal run_id, started
            if message["type"] == "http.response.start" and message["status"] == 200:
                run_id = UUID(Headers(message["headers"])["X-AgentHub-Run-Id"])
            await send(message)
            # The first frame proves the live subscriber is attached. Let this
            # short scripted producer finish its DB writes before the remaining
            # delivery checks. _submit still validates the original SSE through EOF.
            if message.get("body", b"").startswith(b"event: run.started\n"):
                assert run_id is not None
                started = True
                if hub := app.state.coach_run_service.stream_registry.get(run_id):
                    async with asyncio.timeout(30):
                        await hub.wait_closed()

        await app(scope, receive, handoff)

    async with AsyncClient(
        transport=ASGITransport(app=seed), base_url=client.base_url, headers=client.headers
    ) as setup:
        result = await _submit(setup, path, body)
        assert started
        return result


@pytest.mark.parametrize("target", ["status", "resolve", "replay", "retry"])
async def test_remote_commit_between_asgi_handoffs(chat, db_factory, target):
    client, path, _, gateway, _ = chat
    key = {"client_token": uuid4().hex}
    body = {**key, "input_text": "First hint?"}
    run, turn = await _seed_turn(client, path, body)
    detail = f"{path}/runs/{run}"
    sibling = f"/api/v1/coach/conversations/{uuid4()}"
    assert (await client.put(sibling)).status_code == 200
    second, _ = await _seed_turn(client, sibling, body)
    assert second != run
    for suffix in ("", "/stream"):
        assert (await client.get(f"{sibling}/runs/{run}{suffix}")).status_code == 404
    assert (await client.post(f"{sibling}/runs/{run}/cancel")).status_code == 404
    assert (await client.post(sibling + "/turns/resolve", json=key)).json()["run_id"] == str(second)
    replay = _events(await client.get(detail + "/stream"), run)
    cursor = replay[-1]["sequence"]
    assert not (await client.get(detail + f"/stream?after_sequence={cursor}")).content
    assert await _submit(client, path, body) == (run, turn)

    # No shared event, hub or subscription map. Commit through a separate DELETE route
    # after the original reader has already handed off its headers or first SSE frame.
    other = create_app(Settings(testing=True))
    other.state.db_session_factory = db_factory
    sent = []
    committed = False
    streaming = target in {"replay", "retry"}
    async with AsyncClient(
        transport=ASGITransport(app=other), base_url="http://test", headers=client.headers
    ) as revoker:

        async def reader(scope, receive, send):
            async def intercept(message):
                nonlocal committed
                await send(message)
                if committed:
                    sent.append(message.get("body", b""))
                elif (streaming and message.get("body", b"").startswith(b"event:")) or (
                    not streaming and message["type"] == "http.response.start"
                ):
                    assert (await revoker.delete(path)).status_code == 204
                    committed = True

            await client._transport.app(scope, receive, intercept)

        async with AsyncClient(
            transport=ASGITransport(app=reader), base_url="http://test", headers=client.headers
        ) as observer:
            if target == "resolve":
                response = await observer.post(path + "/turns/resolve", json=key)
            elif target == "retry":
                response = await observer.post(path + "/turns/stream", json=body)
            else:
                response = await observer.get(detail + ("/stream" if streaming else ""))
    assert committed and sent == [b""]
    assert response.status_code == 200 and response.headers["cache-control"] == "no-store"
    assert ANSWERS[0] not in response.text
    if streaming:
        assert "run.started" in response.text
    else:
        assert not response.content
    for denied in (
        await client.put(path),
        await client.get(detail),
        await client.get(detail + "/stream"),
        await client.post(detail + "/cancel"),
        await client.post(path + "/turns/resolve", json=key),
        await client.post(path + "/turns/stream", json=body),
    ):
        assert denied.status_code == 404 and ANSWERS[0] not in denied.text
    assert (await client.get(f"{sibling}/runs/{second}")).json()["final_output"] == ANSWERS[1]
    assert len(gateway.requests) == 2
