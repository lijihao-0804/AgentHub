"""Exercise the service and transport against local, synthetic SQLite rows."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import UUID, uuid4

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import create_engine, select, update
from sqlalchemy.orm import Session
from sqlalchemy.pool import QueuePool

from apps.api.auth_dependencies import get_current_principal
from apps.api.dependencies import get_db_session
from apps.api.routes import tenancy
from packages.control_plane.models import (
    AuditLog,
    Organization,
    OrganizationMembership,
    User,
    Workspace,
    WorkspaceMembership,
)
from packages.control_plane.organization_invitations import OrganizationInvitation
from packages.control_plane.services import TenantService
from packages.core import workspace_rls
from packages.core.errors.exceptions import AgentHubError
from packages.core.errors.handlers import install_error_handlers
from packages.core.execution_context.models import PrincipalContext

pytestmark = pytest.mark.asyncio


class LocalSession:
    """Run ORM statements synchronously in memory, without a network or a new driver."""

    def __init__(self, sync):
        self.sync_session = sync
        self.add = sync.add

    def __getattr__(self, name):
        async def call(*args, **kwargs):
            return getattr(self.sync_session, name)(*args, **kwargs)

        return call


def _principal(user_id):
    return PrincipalContext(user_id=str(user_id), request_id="team8", trace_id="team8")


@pytest.fixture
def db():
    engine = create_engine(
        "sqlite://", poolclass=QueuePool, pool_size=1, max_overflow=0, pool_timeout=0.2
    )
    with engine.begin() as conn:
        conn.exec_driver_sql("PRAGMA foreign_keys=ON")
        for row in (
            User,
            Organization,
            OrganizationMembership,
            Workspace,
            WorkspaceMembership,
            OrganizationInvitation,
        ):
            row.__table__.create(conn)
        # PostgreSQL JSONB has no SQLite DDL. Keep the actual ORM inserts.
        conn.exec_driver_sql("""
            CREATE TABLE audit_logs (
                id TEXT PRIMARY KEY, actor_user_id TEXT, organization_id TEXT, workspace_id TEXT,
                action TEXT, resource_type TEXT, resource_id TEXT, request_id TEXT,
                safe_metadata JSON, created_at DATETIME DEFAULT CURRENT_TIMESTAMP
            )
        """)
    with Session(engine, expire_on_commit=False) as sync:
        users = [
            User(
                email=f"{n}@example.test",
                normalized_email=f"{n}@example.test",
                password_hash="synthetic",
                is_active=n != 3,
            )
            for n in range(4)
        ]
        sync.add_all(users)
        sync.flush()
        owner, target, admin, disabled = users
        org = Organization(name="Review", created_by=owner.id)
        sync.add(org)
        sync.flush()
        space = Workspace(organization_id=org.id, name="Isolated")
        sync.add(space)
        sync.add_all(
            [
                OrganizationMembership(organization_id=org.id, user_id=owner.id, role="OWNER"),
                OrganizationMembership(organization_id=org.id, user_id=admin.id, role="ADMIN"),
            ]
        )
        sync.commit()
        yield SimpleNamespace(
            session=LocalSession(sync),
            sync=sync,
            org=org.id,
            space=space.id,
            owner=owner.id,
            admin=admin.id,
            target=target.id,
            disabled=disabled.id,
        )
    engine.dispose()


async def test_team8_invite_and_explicit_acceptance_over_http(db):
    app = FastAPI()
    app.include_router(tenancy.router)
    install_error_handlers(app)
    principal = _principal(db.owner)

    async def who():
        return principal

    async def database():
        try:
            yield db.session
        finally:
            db.sync.rollback()

    app.dependency_overrides[get_current_principal] = who
    app.dependency_overrides[get_db_session] = database
    inbox = "/api/v1/organization-invitations"
    members = f"/api/v1/organizations/{db.org}/members"
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="https://test"
    ) as client:
        for user_id in (db.target, db.disabled, uuid4(), db.admin):
            reply = await client.post(members, json={"user_id": str(user_id), "role": "MEMBER"})
            assert reply.status_code == 202 and reply.json() == {"status": "received"}
        assert len((await client.get(members)).json()) == 2
        assert (await client.get(inbox)).json() == []
        assert list(db.sync.scalars(select(OrganizationInvitation.user_id))) == [db.target]
        principal = _principal(db.target)
        assert (await client.get("/api/v1/organizations")).json() == []
        [item] = (await client.get(inbox)).json()
        assert item["organization_name"] == "Review" and item["role"] == "MEMBER"
        confirm = f"{inbox}/{item['id']}/accept"
        principal = _principal(db.admin)
        assert (await client.post(confirm)).status_code == 404
        principal = _principal(db.target)
        accepted = await client.post(confirm)
        assert accepted.status_code == 201
        assert accepted.json()["user_id"] == str(db.target)
        assert (await client.post(confirm)).status_code == 404
        assert (await client.get(inbox)).json() == []
        assert (await client.get("/api/v1/workspaces")).json() == []
        principal = _principal(db.owner)
        roster = f"/api/v1/workspaces/{db.space}/members"
        assert (
            await client.post(roster, json={"user_id": str(db.target), "role": "VIEWER"})
        ).status_code == 201
        admins = (await client.get(roster)).json()
        assert all(row["email"] for row in admins)
        principal = _principal(db.target)
        visible = (await client.get(roster)).json()
        assert {row["role"] for row in visible} == {"OWNER", "ADMIN", "VIEWER"}
        assert all(row["email"] == "" for row in visible)


@pytest.mark.parametrize(
    "change", ["disabled", "inviter_disabled", "demoted", "expired", "replaced"]
)
async def test_team8_invitation_checks_current_state(db, change):
    tenant = TenantService()
    args = dict(principal=_principal(db.owner), organization_id=db.org, user_id=db.target)
    await tenant.add_organization_member(db.session, **args, role="OWNER")
    invitation = db.sync.scalar(select(OrganizationInvitation))
    original_id = invitation.id
    if change in ("disabled", "inviter_disabled"):
        db.sync.get(User, db.target if change == "disabled" else db.owner).is_active = False
    elif change == "demoted":
        db.sync.get(OrganizationMembership, (db.org, db.owner)).role = "ADMIN"
    elif change == "expired":
        invitation.expires_at = datetime.now(UTC) - timedelta(seconds=60)
    else:
        await tenant.add_organization_member(db.session, **args, role="MEMBER")
    db.sync.commit()
    with pytest.raises(AgentHubError) as exc:
        await tenant.accept_organization_invitation(
            db.session, principal=_principal(db.target), invitation_id=original_id
        )
    assert exc.value.status_code == 404
    assert db.sync.get(OrganizationMembership, (db.org, db.target)) is None


async def test_team8_disabled_worker_rechecks_and_binding_order(db, monkeypatch):
    calls = []

    async def principal(_, actor):
        calls.append(("principal", actor.user_id))

    async def scope(_, workspace_id):
        calls.append(("workspace", workspace_id))

    monkeypatch.setattr(workspace_rls, "bind_principal", principal)
    monkeypatch.setattr(workspace_rls, "bind_membership_workspace", scope)
    service = TenantService()
    user = db.sync.get(User, db.owner)
    actor = _principal(db.owner)
    await service.get_workspace_access(db.session, principal=actor, workspace_id=db.space)
    assert calls == [("principal", str(db.owner)), ("workspace", db.space)]
    db.sync.execute(
        update(User)
        .where(User.id == db.owner)
        .values(is_active=False)
        .execution_options(synchronize_session=False)
    )
    assert user.is_active
    calls.clear()
    with pytest.raises(AgentHubError) as denied:
        await service.get_workspace_access(db.session, principal=actor, workspace_id=db.space)
    assert denied.value.status_code == 401 and calls == []
    with pytest.raises(AgentHubError):
        await service.list_workspaces(db.session, principal=actor)
    assert calls == []
    with pytest.raises(AgentHubError):
        await service.get_workspace_access(
            db.session, principal=_principal(db.target), workspace_id=db.space
        )
    assert calls == [("principal", str(db.target))]


async def test_team8_denial_never_commits_business_changes_and_audits_after_release(db):
    org = db.sync.get(Organization, db.org)
    org.name = "uncommitted"
    db.sync.flush()
    for _ in range(10):
        with pytest.raises(AgentHubError) as exc:
            await TenantService().get_workspace_access(
                db.session, principal=_principal(db.target), workspace_id=db.space
            )
        assert exc.value.code == "RESOURCE_NOT_FOUND"
        assert org.name == "uncommitted"
    db.sync.rollback()
    assert org.name == "Review"
    events = list(db.sync.scalars(select(AuditLog)))
    assert 0 < len(events) < 10 and all(x.action == "authorization_denied" for x in events)


async def test_team8_post_commit_lookup_has_public_not_found(db):
    with pytest.raises(AgentHubError) as exc:
        await tenancy._member_email(db.session, UUID(int=0))
    assert exc.value.status_code == 404
