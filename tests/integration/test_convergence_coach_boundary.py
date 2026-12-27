"""Two ASGI apps share isolated PostgreSQL, never an authorization dependency."""

from uuid import uuid4

import httpx

from apps.api.app import create_app
from apps.run_policies import run_policies
from packages.agent_runtime.models import AgentRun
from packages.agent_runtime.runtime import AgentRunService
from packages.approvals.service import ApprovalService
from packages.control_plane.models import (
    OrganizationMembership,
    User,
    Workspace,
    WorkspaceMembership,
)
from packages.core.config.settings import Settings
from packages.threads.models import AgentThread
from tests.integration.test_coach_chat import (
    ANSWERS,
    _events,
    _submit,
    chat,
    db_factory,
    migrated_database,
    pytestmark,
)
from tests.integration.test_thread_history_m3 import _add_exchange, _create_thread
from tests.support.team8_auth import session_token

__all__ = ["chat", "db_factory", "migrated_database", "pytestmark"]


async def _controls(factory, workspace, thread, run):
    # Same workspace, actor, agent and version. Only the Coach binding differs.
    async with factory() as session:
        source = await session.get(AgentRun, run)
        bound = await session.get(AgentThread, thread)
        tenant = await session.get(Workspace, workspace)
        actor = source.created_by
        assert source.thread_id == thread and bound.created_by == actor
        ids = dict(
            workspace_id=workspace,
            user_id=actor,
            agent_id=bound.agent_id,
            version_id=source.agent_version_id,
        )
        email = f"boundary-{uuid4().hex}@example.test"
        peer = User(email=email, normalized_email=email, password_hash="unused")
        session.add(peer)
        await session.flush()
        session.add(
            OrganizationMembership(
                organization_id=tenant.organization_id, user_id=peer.id, role="MEMBER"
            )
        )
        session.add(WorkspaceMembership(workspace_id=workspace, user_id=peer.id, role="DEVELOPER"))
        readers = actor, peer.id
        await session.commit()
    ordinary = await _create_thread(factory, ids)
    _, public_run = await _add_exchange(
        factory,
        ids,
        thread_id=ordinary,
        sequence=1,
        user_input="OrdinaryQuestion",
        final_output="OrdinaryAnswer",
    )
    return readers, ordinary, public_run


async def _workspace_reads(client, headers, ordinary, public_run, thread, run, private):
    async def read(path, status):
        response = await client.get(path, headers=headers)
        assert response.status_code == status, (path, response.status_code)
        for marker in private:
            assert marker not in response.text and marker not in str(response.headers)
        return response.json()

    # A missing membership, a reader-only token or a dedicated-app 404 must fail here.
    detail = await read(f"agent-runs/{public_run}", 200)
    assert detail["input_text"] == "OrdinaryQuestion" and detail["final_output"] == "OrdinaryAnswer"
    turns = await read(f"threads/{ordinary}/turns", 200)
    assert turns[0]["final_output"] == "OrdinaryAnswer"
    threads = await read("threads?include_turn_count=true", 200)
    assert str(ordinary) in {item["id"] for item in threads}
    runs = await read("runs", 200)
    assert str(public_run) in {item["id"] for item in runs["items"]}
    for path in (
        f"threads/{thread}",
        f"threads/{thread}/turns",
        f"agent-runs/{run}",
        f"agent-runs/{run}/steps",
        f"agent-runs/{run}/stream?after_sequence=0",
        f"agent-runs/{run}/approvals",
        f"runs/{run}",
        f"runs/{run}/steps",
        f"runs/{run}/tools",
        f"runs/{run}/feedback",
    ):
        await read(path, 404)


async def test_workspace_readers_cannot_browse_active_or_revoked_coach(
    chat, db_factory, monkeypatch
):
    coach, path, thread, gateway, workspace = chat
    question = "CoachBoundary" + uuid4().hex
    run, turn = await _submit(coach, path, dict(input_text=question, client_token=uuid4().hex))
    readers, ordinary, public_run = await _controls(db_factory, workspace, thread, run)
    private = (question, ANSWERS[0], str(thread), str(turn), str(run))
    target = f"{path}/runs/{run}"
    prefix = f"/api/v1/workspaces/{workspace}/"

    # The dedicated app rejects every workspace URL before routing. Build a
    # separate normal API worker so the test actually reaches the read services.
    with monkeypatch.context() as env:
        env.delenv("AGENTHUB_COACH_TOKEN")
        settings = Settings(testing=True)
        app = create_app(settings)
    assert not app.state.dedicated_coach
    app.state.db_session_factory = db_factory
    service = AgentRunService(
        db_factory, approval_service=ApprovalService(db_factory), **run_policies()
    )
    app.state.agent_run_service = service
    identities = [
        {"Authorization": "Bearer " + await session_token(db_factory, reader, settings)}
        for reader in readers
    ]
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test" + prefix
        ) as client:
            for revoked in (False, True):
                if revoked:
                    assert (await coach.delete(path)).status_code == 204
                # The service bearer itself is not a workspace login. Test the
                # underlying actor's real workspace JWT separately below.
                for url in (f"agent-runs/{run}", f"threads/{thread}/turns"):
                    denied = await client.get(
                        url,
                        headers={
                            "Authorization": coach.headers["Authorization"],
                            "X-Coach-Subject": coach.headers["X-Coach-Subject"],
                        },
                    )
                    assert denied.status_code == 401
                    assert all(word not in denied.text for word in private)
                for headers in identities:
                    await _workspace_reads(
                        client, headers, ordinary, public_run, thread, run, private
                    )
                status = await coach.get(target)
                replay = await coach.get(target + "/stream?after_sequence=0")
                if revoked:
                    assert status.status_code == replay.status_code == 404
                    assert all(word not in status.text + replay.text for word in private)
                else:
                    assert status.status_code == 200
                    assert status.json()["thread_id"] == str(thread)
                    assert status.json()["final_output"] == ANSWERS[0]
                    assert _events(replay, run)[-1]["payload"]["output"] == ANSWERS[0]
                assert len(gateway.requests) == 1
    finally:
        await service.stream_registry.aclose()
