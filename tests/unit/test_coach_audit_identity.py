"""Local ASGI audit with a synthetic service member and in-memory Coach records."""

import asyncio
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
from sqlalchemy.orm import Session

from apps.api.coach_auth import coach_access
from apps.api.routes import coach, coach_recovery, coach_runs
from packages.agent_runtime.events import AgentEvent
from packages.agent_runtime.models import AgentRun
from tests.unit.test_coach_presentation_read import site, store

__all__ = ["site", "store"]
pytestmark = pytest.mark.asyncio


def _routes(site):
    site.app.include_router(coach.router)
    site.app.include_router(coach_recovery.router)
    return site.path.split("/runs/")[0]


async def test_cancelled_delete_after_commit_cuts_off_existing_replay(site, monkeypatch):
    path = _routes(site)
    started, resume = asyncio.Event(), asyncio.Event()
    committed, finish = asyncio.Event(), asyncio.Event()

    @asynccontextmanager
    async def transaction():
        with Session(site.store.engine) as db, db.begin():
            yield SimpleNamespace(get=AsyncMock(side_effect=db.get), sync_session=db)
        # SQLAlchemy commits and closes the session in a shielded task.
        # The caller can be cancelled after the commit but before __aexit__ returns.
        committed.set()
        await finish.wait()

    site.app.state.db_session_factory.begin = transaction
    monkeypatch.setattr(coach, "active_coach_runs", AsyncMock(return_value=[]))

    async def replay(*args, **kwargs):
        started.set()
        await resume.wait()
        yield AgentEvent(
            sequence=1,
            type="message.delta",
            request_id="test",
            run_id=str(site.store.run),
            agent_version_id=str(site.store.rows[AgentRun]["agent_version_id"]),
            timestamp=datetime.now(UTC),
            payload={"delta": "private-after-commit"},
        )

    monkeypatch.setattr(
        coach_runs, "get_coach_runtime", lambda _: SimpleNamespace(attach_stream=replay)
    )
    async with asyncio.timeout(4):
        reader = asyncio.create_task(site.client.get(site.path + "/stream"))
        try:
            await started.wait()
            deletion = asyncio.create_task(site.client.delete(path))
            await committed.wait()
            assert not site.app.state.coach_subscriptions or all(
                stop.is_set()
                for stop in site.app.state.coach_subscriptions.get(site.store.keys["thread_id"], ())
            )
            deletion.cancel()
            finish.set()
            with pytest.raises(asyncio.CancelledError):
                await deletion
            assert (await site.client.get(site.path)).status_code == 404
        finally:
            finish.set()
            resume.set()
            response = await reader
    assert response.status_code == 200
    assert "private-after-commit" not in response.text
    assert not site.app.state.coach_subscriptions


async def test_same_service_member_different_subject_hidden_across_routes(site, monkeypatch):
    path = _routes(site)
    token = {"client_token": site.store.token}
    receipt = await site.client.post(path + "/turns/resolve", json=token)
    assert receipt.json()["run_id"] == str(site.store.run)
    runtime = Mock(side_effect=AssertionError("must not open a runtime"))
    monkeypatch.setattr(coach_runs, "get_coach_runtime", runtime)
    other = replace(site.access, subject_id=uuid4())
    site.app.dependency_overrides[coach_access] = lambda: other
    for method, target, body in [
        ("GET", site.path, None),
        ("GET", site.path + "/stream?after_sequence=1", None),
        ("POST", site.path + "/cancel", None),
        ("POST", path + "/turns/resolve", token),
        ("POST", path + "/proposals", token | {"input_text": "完整同步LeetCode"}),
    ]:
        response = await site.client.request(method, target, json=body)
        assert response.status_code == 404
        assert response.json()["error"]["code"] == "THREAD_NOT_FOUND"
    runtime.assert_not_called()
    site.app.dependency_overrides[coach_access] = lambda: site.access
    assert (await site.client.get(site.path)).json()["final_output"] == "answer"


async def test_rollback_does_not_stop_same_thread_readers(site):
    path = _routes(site)
    stop = asyncio.Event()
    site.app.state.coach_subscriptions = {site.store.keys["thread_id"]: {stop}}

    @asynccontextmanager
    async def abort():
        with Session(site.store.engine) as db, db.begin():
            yield SimpleNamespace(get=AsyncMock(side_effect=db.get), sync_session=db)
            db.flush()
            raise RuntimeError("synthetic rollback")

    site.app.state.db_session_factory.begin = abort
    with pytest.raises(RuntimeError, match="synthetic rollback"):
        await site.client.delete(path)
    assert not stop.is_set()
    assert (await site.client.get(site.path)).json()["final_output"] == "answer"


async def test_commit_callback_survives_cancelled_request_scope(site, monkeypatch):
    path = _routes(site)
    stop = asyncio.Event()
    site.app.state.coach_subscriptions = {site.store.keys["thread_id"]: {stop}}
    entered, release = asyncio.Event(), asyncio.Event()
    tasks = []

    @asynccontextmanager
    async def transaction():
        db = Session(site.store.engine)

        async def commit():
            with db:
                entered.set()
                await release.wait()
                db.commit()

        try:
            yield SimpleNamespace(get=AsyncMock(side_effect=db.get), sync_session=db)
        except BaseException:
            db.close()
            raise
        # Match AsyncSession's shielded transaction and session cleanup.
        tasks.append(asyncio.create_task(commit()))
        await asyncio.shield(tasks[0])

    site.app.state.db_session_factory.begin = transaction
    monkeypatch.setattr(coach, "active_coach_runs", AsyncMock(return_value=[]))
    async with asyncio.timeout(4):
        deletion = asyncio.create_task(site.client.delete(path))
        try:
            await entered.wait()
            deletion.cancel()
            with pytest.raises(asyncio.CancelledError):
                await deletion
            assert not stop.is_set()
        finally:
            release.set()
            await asyncio.gather(*tasks)
    assert stop.is_set()
    assert (await site.client.get(site.path)).status_code == 404
