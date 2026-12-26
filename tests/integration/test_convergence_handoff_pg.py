"""Synthetic project isolation and post-close access on the migrated test database."""

import asyncio
import os
from uuid import UUID

import pytest
from sqlalchemy import select

from apps.api.schemas.handoffs import HandoffResponse
from packages.control_plane.models import AuditLog, WorkspaceMembership
from packages.control_plane.rbac import resolve_permissions
from packages.core.errors.exceptions import AgentHubError
from packages.handoffs.service import HandoffService
from packages.memory.contracts import MemoryCandidate
from packages.memory.service import MemoryAdminService
from packages.memory.store import SqlAlchemyMemoryStore
from tests.integration.test_handoff_lifecycle import member, seed
from tests.integration.test_m5a_approval_runtime import db_factory as db_factory
from tests.integration.test_m5a_approval_runtime import migrated_database as migrated_database

pytestmark = [
    pytest.mark.integration,
    pytest.mark.asyncio,
    pytest.mark.skipif(
        not os.environ.get("AGENTHUB_TEST_DATABASE_URL", "").strip(),
        reason="isolated DB required",
    ),
]


def _granted(context):
    # The runtime seed only grants tool/run permissions. Capture the real role
    # at admission, then deliberately keep that context across a later downgrade.
    permissions = resolve_permissions(context.organization.org_role, context.workspace_role)
    return context.model_copy(update={"permissions": permissions})


async def test_concurrent_project_switch_and_archived_replay(db_factory):
    base, thread, _ = await seed(db_factory)
    _, second = await member(db_factory, base)
    people = (_granted(base["context"]), _granted(second))
    store = SqlAlchemyMemoryStore(db_factory)
    admin = MemoryAdminService()
    keys = dict(workspace_id=thread.workspace_id, agent_id=thread.agent_id)

    async def exercise(ctx, first, other):
        owner = UUID(ctx.user_id)
        expected = {}
        # Identical text across owners makes the persisted row ID decisive.
        for project in ("alpha", "beta", "gamma"):
            tag = "Project ： gamma" if project == "gamma" else f"project:{project}"
            async with db_factory() as session:
                row = await admin.create(
                    session,
                    ctx,
                    agent_id=thread.agent_id,
                    content=f"Weekly release checklist for {project}",
                    scope_tags=["work", tag],
                )
                expected[project] = (row.id, row.content)
        return owner, expected, (first, other, first)

    actors = await asyncio.gather(
        exercise(people[0], "alpha", "beta"), exercise(people[1], "beta", "alpha")
    )

    async def recall(owner, project):
        rows = await store.select(
            **keys,
            owner_user_id=owner,
            active_scope_tags=("work", f"project:{project}"),
            query="weekly release",
            limit=10,
        )
        return [(row.id, row.content) for row in rows]

    for position in range(3):
        actual = await asyncio.gather(
            *(recall(owner, route[position]) for owner, _, route in actors)
        )
        assert actual == [[expected[route[position]]] for _, expected, route in actors]

    owner, expected, _ = actors[0]
    other, intact, _ = actors[1]
    assert await store.govern_active_memories(**keys, owner_user_id=owner, max_active=0) == 3
    assert not await store.record(
        **keys,
        owner_user_id=owner,
        source_run_id=None,
        thread_id=None,
        candidates=(MemoryCandidate(kind="FACT", content=expected["alpha"][1]),),
    )
    assert await recall(owner, "alpha") == []
    assert await recall(other, "alpha") == [intact["alpha"]]


async def test_closed_handoff_downgrade_redacts_and_denies_replay(db_factory):
    base, thread, source = await seed(db_factory)
    worker, ctx = await member(db_factory, base)
    actor = _granted(ctx)
    owner = _granted(base["context"])
    service = HandoffService(db_factory)
    case = await service.open(owner, source.id)
    await service.claim(actor, case.id, expected_version=1)
    payload = dict(expected_version=2, reason="private closure", unresolved_items=["private item"])
    closed, replay = await asyncio.gather(
        service.close(actor, case.id, **payload), service.close(actor, case.id, **payload)
    )
    assert closed.id == replay.id == case.id and closed.version == replay.version == 3
    assert closed.closure_reason == replay.closure_reason == payload["reason"]

    async with db_factory() as session:
        membership = await session.get(WorkspaceMembership, (thread.workspace_id, worker.id))
        membership.role = "VIEWER"
        await session.commit()

    detail = await service.get_for_artifact(actor, source.id)
    [listed] = await service.list_for_thread(actor, thread.id)
    for item in (detail, listed):
        response = HandoffResponse.model_validate(item)
        assert response.id == case.id and response.status == "CLOSED"
        assert response.closure_reason is None and response.unresolved_items == []
        assert "private" not in response.model_dump_json()
    with pytest.raises(AgentHubError) as denied:
        await service.close(actor, case.id, **payload)
    assert denied.value.status_code == 403
    retained = await service.get_for_artifact(owner, source.id)
    assert retained.closure_reason == payload["reason"]
    assert retained.unresolved_items == payload["unresolved_items"]
    async with db_factory() as session:
        logs = list(
            await session.scalars(select(AuditLog).where(AuditLog.resource_id == str(case.id)))
        )
        assert sorted(log.action for log in logs) == [
            "handoff.claimed",
            "handoff.closed",
            "handoff.opened",
        ]
        assert "private" not in str([log.safe_metadata for log in logs])
