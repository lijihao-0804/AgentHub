"""Anonymous repository snapshots through Coach ASGI and isolated PostgreSQL."""

import time
from uuid import uuid4

import pytest
from sqlalchemy import select

from packages.threads.coach_requests import CoachRequest
from tests.integration.test_coach_actions import _check_activity
from tests.integration.test_coach_code import _open
from tests.integration.test_coach_publish import (
    TEST_DATABASE_URL,
    classroom,
    db_factory,
    migrated_database,
)

__all__ = ["db_factory", "migrated_database"]
pytestmark = [
    pytest.mark.integration,
    pytest.mark.asyncio,
    pytest.mark.skipif(not TEST_DATABASE_URL, reason="isolated PostgreSQL required"),
]

_EMPTY = {"code": "R01", "language": "python", "size": 0}
_STRONG = {
    "code": "R02",
    "language": "python",
    "size": 2,
    "recent": 3,
    "commits": 3,
    "prs": 2,
    "tests": 2,
}


def _snapshot(*, first=_EMPTY, second=_STRONG):
    return {"expires_at": int(time.time()) + 90, "candidates": [first, second]}


async def _check_no_history(factory, model, thread):
    await _check_activity(factory, model, thread)
    async with factory() as session:
        reserved = select(CoachRequest.client_token).where(CoachRequest.thread_id == thread)
        assert await session.scalar(reserved) is None


async def test_repository_choice_requires_identity_and_live_binding(db_factory, monkeypatch):
    client, owner, model = await classroom(db_factory, monkeypatch)
    other = owner | {"X-Coach-Subject": str(uuid4())}
    async with client:
        path, thread = await _open(client, owner)
        url = path + "/repository-choice"
        body = _snapshot()
        for headers, status in (
            ({"X-Coach-Subject": owner["X-Coach-Subject"]}, 401),
            (owner | {"Authorization": "Bearer " + uuid4().hex}, 401),
            ({"Authorization": owner["Authorization"]}, 400),
            (other, 404),
        ):
            response = await client.post(url, headers=headers, json=body)
            assert response.status_code == status

        unbound = f"/api/v1/coach/conversations/{uuid4()}/repository-choice"
        assert (await client.post(unbound, headers=owner, json=body)).status_code == 404
        for suffix, extra in (
            ("?source=browser", {}),
            ("", {"Cookie": "source=browser"}),
            ("", {"Origin": "https://example.invalid"}),
        ):
            response = await client.post(url + suffix, headers=owner | extra, json=body)
            assert response.is_client_error

        assert (await client.post(url, headers=owner, json=body)).status_code == 200
        assert (await client.delete(path, headers=owner)).status_code == 204
        assert (await client.post(url, headers=owner, json=body)).status_code == 404
        await _check_no_history(db_factory, model, thread)


async def test_repository_choice_uses_only_current_evidence_and_clarifies_ties(
    db_factory, monkeypatch
):
    client, owner, model = await classroom(db_factory, monkeypatch)
    async with client:
        path, thread = await _open(client, owner)
        url = path + "/repository-choice"
        response = await client.post(url, headers=owner, json=_snapshot())
        assert response.status_code == 200, response.text
        assert response.json() == {
            "decision": "recommend",
            "candidate": "R02",
            "reason": "evidence",
        }

        # The same codes now have equal evidence. The previous winner must not break the tie.
        tied = _snapshot(first=_STRONG | {"code": "R01"})
        response = await client.post(url, headers=owner, json=tied)
        assert response.status_code == 200, response.text
        assert response.json() == {
            "decision": "clarify",
            "candidate": None,
            "reason": "ambiguous",
        }
        await _check_no_history(db_factory, model, thread)


async def test_opt_in_latest_push_is_anonymous_ephemeral_and_revocable(db_factory, monkeypatch):
    client, owner, model = await classroom(db_factory, monkeypatch)
    async with client:
        path, thread = await _open(client, owner)
        url = path + "/repository-choice"
        first = {"code": "R01", "size": 3, "language": "python", "recent": 3, "push_rank": 20}
        second = first | {"code": "R02", "size": 1, "push_rank": 1}
        body = _snapshot(first=first, second=second)
        legacy = await client.post(url, headers=owner, json=body)
        assert legacy.json()["reason"] == "ambiguous"
        body["tie_break"] = "latest_push"
        other = owner | {"X-Coach-Subject": str(uuid4())}
        assert (await client.post(url, headers=other, json=body)).status_code == 404
        result = await client.post(url, headers=owner, json=body)
        assert result.status_code == 200 and result.headers["cache-control"] == "no-store"
        assert result.json() == {
            "decision": "recommend",
            "candidate": "R02",
            "reason": "latest_push",
        }
        first["push_rank"] = 1
        tied = await client.post(url, headers=owner, json=body)
        assert tied.json() == {"decision": "clarify", "candidate": None, "reason": "ambiguous"}
        first.pop("push_rank")
        assert (await client.post(url, headers=owner, json=body)).json() == tied.json()
        assert (await client.delete(path, headers=owner)).status_code == 204
        assert (await client.post(url, headers=owner, json=body)).status_code == 404
        await _check_no_history(db_factory, model, thread)


async def test_repository_choice_rejects_private_fields_without_echo(db_factory, monkeypatch):
    client, owner, model = await classroom(db_factory, monkeypatch)
    marker = "PrivateRepositoryCanary"
    async with client:
        path, thread = await _open(client, owner)
        url = path + "/repository-choice"
        for body in (
            _snapshot() | {"account": marker},
            _snapshot() | {"input_text": marker},
            _snapshot() | {marker: "unexpected"},
            _snapshot(first=_EMPTY | {"name": marker}),
            _snapshot(second=_STRONG | {"repository_name": marker}),
            _snapshot(second=_STRONG | {"path": f"src/{marker}.py"}),
            _snapshot(second=_STRONG | {"url": f"https://example.invalid/{marker}"}),
            _snapshot(second=_STRONG | {"language": marker}),
        ):
            response = await client.post(url, headers=owner, json=body)
            assert response.status_code == 422
            assert marker not in response.text
            assert marker not in str(response.headers)
        await _check_no_history(db_factory, model, thread)


async def test_repository_choice_rejects_expired_or_overlong_snapshots(db_factory, monkeypatch):
    client, owner, model = await classroom(db_factory, monkeypatch)
    async with client:
        path, thread = await _open(client, owner)
        url = path + "/repository-choice"
        for offset in (-1, 180):
            body = _snapshot() | {"expires_at": int(time.time()) + offset}
            response = await client.post(url, headers=owner, json=body)
            assert response.status_code == 422
        await _check_no_history(db_factory, model, thread)
