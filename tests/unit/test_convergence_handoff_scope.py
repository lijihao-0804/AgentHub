"""Synthetic, in-memory checks of the actual record predicates and replay paths."""

from unittest.mock import Mock
from uuid import UUID, uuid4

import pytest
from sqlalchemy import func, select

from packages.artifacts.models import Artifact
from packages.artifacts.schemas import SUPPORT_HANDOFF
from packages.control_plane.models import (
    OrganizationMembership,
    User,
    Workspace,
    WorkspaceMembership,
)
from packages.control_plane.rbac import VIEWER_PERMISSIONS
from packages.core.errors.exceptions import AgentHubError
from packages.handoffs.models import HandoffCase
from packages.handoffs.service import HandoffService
from packages.memory.store import SqlAlchemyMemoryStore
from packages.support import service as support
from packages.threads.models import AgentThread
from packages.tools.models import Customer
from tests.unit.test_mem_p1a_governance import OfflineVectors, db  # noqa: F401
from tests.unit.test_support_access import _state, records  # noqa: F401


@pytest.fixture
def cases(records):  # noqa: F811
    session, context, _, _, member = records
    database = session.scalar.side_effect.__self__
    sql = database.connection().exec_driver_sql
    for model in (Artifact, HandoffCase, AgentThread):
        columns = ", ".join(
            f"{c.name} " + ("INTEGER" if c.name == "version" else "TEXT")
            for c in model.__table__.columns
        )
        sql(f"CREATE TABLE {model.__tablename__} ({columns})")
    for table in ("coach_bindings", "coach_requests"):
        sql(f"CREATE TABLE {table} (thread_id TEXT)")
    thread = uuid4()
    wid = UUID(context.workspace_id)
    sql("INSERT INTO agent_threads (id, workspace_id) VALUES (?,?)", (thread.hex, wid.hex))
    source = Artifact(
        id=uuid4(),
        thread_id=thread,
        workspace_id=wid,
        type=SUPPORT_HANDOFF,
        title="synthetic",
        content={},
        created_by=UUID(context.user_id),
    )
    database.add(source)
    database.flush()
    session.__aenter__.return_value = session
    session.add = database.add
    session.commit.side_effect = database.flush
    for method in ("get", "flush", "refresh"):
        getattr(session, method).side_effect = getattr(database, method)
    service = HandoffService(lambda: session)
    service.audit = Mock()
    return service, context, database, member, source


@pytest.mark.asyncio
@pytest.mark.parametrize("table", ["coach_bindings", "coach_requests"])
@pytest.mark.parametrize("route", ["open", "detail", "change", "list"])
async def test_reserved_thread_blocks_reads_and_replay(cases, table, route):
    service, ctx, database, _, source = cases
    row = await service.open(ctx, source.id)
    database.connection().exec_driver_sql(
        f"INSERT INTO {table} VALUES (?)", (source.thread_id.hex,)
    )
    with pytest.raises(AgentHubError) as exc:
        if route == "open":
            await service.open(ctx, source.id)
        elif route == "detail":
            await service.get_for_artifact(ctx, source.id)
        elif route == "list":
            await service.list_for_thread(ctx, source.thread_id)
        else:
            await service.claim(ctx, row.id, expected_version=1)
    assert exc.value.status_code == 404
    assert service.audit.call_count == 1


@pytest.mark.asyncio
async def test_other_operator_is_scoped_to_current_workspace(cases, records):  # noqa: F811
    service, ctx, database, _, source = cases
    session = records[0]
    row = await service.open(ctx, source.id)
    other = database.scalar(select(Workspace).where(Workspace.id != source.workspace_id))
    actor = uuid4()
    database.add_all(
        [
            User(
                id=actor,
                email="b@test",
                normalized_email="b@test",
                password_hash="-",
                is_active=True,
            ),
            OrganizationMembership(
                organization_id=other.organization_id, user_id=actor, role="MEMBER"
            ),
            WorkspaceMembership(
                workspace_id=other.id,
                organization_id=other.organization_id,
                user_id=actor,
                role="DEVELOPER",
            ),
        ]
    )
    payload = ctx.model_dump()
    payload["organization"]["principal"]["user_id"] = str(actor)
    payload["workspace_id"] = str(other.id)
    second = type(ctx).model_validate(payload)
    foreign_customer = database.scalar(
        select(Customer.id).where(Customer.workspace_id == source.workspace_id)
    )
    for operation in (
        lambda: service.open(second, source.id),
        lambda: service.claim(second, row.id, expected_version=1),
        lambda: service.get_for_artifact(second, source.id),
        lambda: support.list_tickets(session, second, foreign_customer, limit=5, offset=0),
    ):
        with pytest.raises(AgentHubError) as exc:
            await operation()
        assert exc.value.status_code == 404
    assert service.audit.call_count == 1
    page = await support.list_customers(session, second, q="shared", limit=5, offset=0)
    assert [item.name for item in page["items"]] == ["foreign"]


@pytest.mark.asyncio
async def test_open_close_replay_and_permission_intersection(cases):
    service, ctx, database, member, source = cases
    row = await service.open(ctx, source.id)
    assert (await service.open(ctx, source.id)).id == row.id
    await service.claim(ctx, row.id, expected_version=1)
    close = dict(expected_version=2, reason="synthetic closure", unresolved_items=["pending"])
    await service.close(ctx, row.id, **close)
    assert (await service.close(ctx, row.id, **close)).version == 3
    assert database.scalar(select(func.count()).select_from(HandoffCase)) == 1
    assert service.audit.call_count == 3
    limited = ctx.model_copy(update={"permissions": VIEWER_PERMISSIONS})
    assert not (await service.get_for_artifact(limited, source.id)).closure_reason
    member.role = "VIEWER"
    assert not (await service.get_for_artifact(ctx, source.id)).unresolved_items
    with pytest.raises(AgentHubError) as exc:
        await service.close(ctx, row.id, **close)
    assert exc.value.status_code == 403 and service.audit.call_count == 3


def test_replayed_create_and_cancel_cannot_reopen_or_duplicate_evidence():
    state = _state()
    cancel = dict(
        run_id="c",
        tool_identity="cancel_ticket",
        status="SUCCEEDED",
        arguments={"ticket_ref": "TK-1", "reason": "cancel"},
        data={"ticket_ref": "TK-1"},
    )
    assert state.observe_action_result(**cancel)
    frozen = state.to_dict()
    assert not state.observe_action_result(
        run_id="r",
        tool_identity="create_ticket",
        status="SUCCEEDED",
        arguments={"customer_ref": "A", "order_id": "o", "subject": "local"},
        data={"ticket_ref": "TK-1", "status": "OPEN"},
    )
    assert state.to_dict() == frozen
    assert not state.observe_action_result(**cancel)
    assert state.to_dict() == frozen
    assert not state.observe_tool_result(
        run_id="r",
        tool_identity="query_tickets",
        status="SUCCEEDED",
        arguments={"customer_ref": "A"},
        data={"tickets": [{"ticket_id": "id1", "ticket_ref": "TK-1", "status": "OPEN"}]},
    )
    assert state.to_dict() == frozen


@pytest.mark.parametrize("status", ["CLOSED", "CANCELLED"])
@pytest.mark.parametrize("alias", [{}, {"ticket_id": "id1"}])
def test_terminal_read_survives_snapshot_and_stale_open(status, alias):
    state = _state()
    ticket = {"ticket_ref": "TK-1", "order_id": "o", "subject": "local"}
    assert state.observe_authoritative_tickets([{**ticket, "status": status, **alias}])
    state = type(state).from_dict(state.to_dict())
    frozen = state.to_dict()
    assert not state.observe_tool_result(
        run_id="earlier",
        tool_identity="query_tickets",
        status="SUCCEEDED",
        arguments={"customer_ref": "A"},
        data={"tickets": [{**ticket, "status": "OPEN"}]},
    )
    assert state.to_dict() == frozen
    assert [item["status"] for item in state.ticket_issue_dimensions()] == [status]
    assert not state.ticket_issue_dimensions()[0]["reuse_eligible"]


def test_terminal_ticket_seen_before_create_receipt_remains_closed():
    state = _state()
    ticket = {"ticket_ref": "TK-2", "order_id": "o", "subject": "other"}
    assert state.observe_authoritative_tickets([{**ticket, "status": "CLOSED"}])
    frozen = state.to_dict()
    assert not state.observe_action_result(
        run_id="earlier",
        tool_identity="create_ticket",
        status="SUCCEEDED",
        arguments={"customer_ref": "A", "order_id": "o", "subject": "other"},
        data={**ticket, "ticket_id": "id2", "status": "OPEN"},
    )
    assert state.to_dict() == frozen


@pytest.mark.parametrize("action", ["create_ticket", "cancel_ticket"])
def test_wrong_target_receipt_does_not_change_tickets(action):
    state = _state()
    frozen = state.to_dict()
    assert not state.observe_action_result(
        run_id="r2",
        tool_identity=action,
        status="SUCCEEDED",
        arguments={"customer_ref": "A", "order_id": "o", "ticket_ref": "TK-1", "reason": "x"},
        data={"ticket_ref": "TK-2", "order_id": "other"},
    )
    assert state.to_dict() == frozen


@pytest.mark.asyncio
async def test_two_users_two_projects_and_archive_tombstone(db):  # noqa: F811
    vectors = OfflineVectors()
    store = SqlAlchemyMemoryStore(db.factory, embedder=vectors)
    users = (db.keys["owner_user_id"], uuid4())
    for user in users:
        db.add("foreign weekly report", owner=user, scope_tags=["work", "Project ： gamma"])
        for project in ("alpha", "beta"):
            db.add(
                f"weekly report {user} {project}",
                owner=user,
                scope_tags=["work", f"project:{project}"],
            )
    for user in users:
        for visit, project in enumerate(("alpha", "beta", "alpha")):
            vectors.seen.clear()
            selected = await store.select(
                **dict(db.keys, owner_user_id=user),
                active_scope_tags=("work", f"project:{project}"),
                query="weekly report",
                limit=5,
            )
            assert len(selected) == 1
            expected = f"weekly report {user} {project}"
            assert selected[0].content == expected
            # A repeated visit may be served entirely from the vector cache.
            if visit < 2:
                assert vectors.seen == [expected]
            else:
                assert set(vectors.seen) <= {expected}
    row = db.add("archived weekly report", provenance={"archived_at": None})
    row.status = "INVALIDATED"
    await db.adapter.flush()
    assert not await store.reactivate(workspace_id=row.workspace_id, memory_id=row.id)
