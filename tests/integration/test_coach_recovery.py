"""A receipt can be recovered without possession or retransmission of the attachment."""

import asyncio
from uuid import uuid4

import pytest
from sqlalchemy import select

from packages.threads.coach_models import CoachBinding
from tests.integration.test_coach_chat import (
    TEST_DATABASE_URL,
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


async def test_lost_headers_require_a_live_owner_bound_run(chat):
    client, path, thread, gateway, _ = chat
    key = {"client_token": uuid4().hex}
    url = path + "/turns/resolve"
    assert (await client.post(url, json=key)).status_code == 404
    assert (await client.post(url, json={**key, "input_text": "no"})).status_code == 422
    assert (await client.post(url, json={"client_token": "bad"})).status_code == 422
    run, turn = await _submit(client, path, {**key, "input_text": "First hint?"})
    for _ in range(2):
        response = await client.post(url, json=key)
        assert response.status_code == 200, response.text
        assert response.headers["cache-control"] == "no-store"
        assert response.json() == {
            "run_id": str(run),
            "turn_id": str(turn),
            "thread_id": str(thread),
        }
    foreign = {"X-Coach-Subject": str(uuid4())}
    assert (await client.post(url, json=key, headers=foreign)).status_code == 404
    other = f"/api/v1/coach/conversations/{uuid4()}"
    assert (await client.put(other)).status_code == 200
    assert (await client.post(other + "/turns/resolve", json=key)).status_code == 404
    second, _ = await _submit(client, other, {**key, "input_text": "Second hint?"})
    assert second != run
    assert (await client.post(url, json=key)).json()["run_id"] == str(run)
    assert (await client.delete(path)).status_code == 204
    assert (await client.post(url, json=key)).status_code == 404
    assert len(gateway.requests) == 2


async def test_foreign_revoke_does_not_wait_for_the_owners_lock(chat, db_factory):
    client, path, thread, _, _ = chat
    async with db_factory.begin() as session:
        owner = await session.scalar(
            select(CoachBinding).where(CoachBinding.thread_id == thread).with_for_update()
        )
        assert owner and owner.revoked_at is None
        async with asyncio.timeout(4):
            denied = await client.delete(path, headers={"X-Coach-Subject": str(uuid4())})
        assert denied.status_code == 404
    assert (await client.put(path)).json()["thread_id"] == str(thread)
