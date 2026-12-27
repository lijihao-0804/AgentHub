"""Isolated PostgreSQL acceptance for member governance and role constraints."""

from __future__ import annotations

import asyncio
import os
from collections.abc import AsyncIterator
from pathlib import Path
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, select, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from packages.control_plane.models import (
    AuditLog,
    Organization,
    OrganizationMembership,
    User,
    Workspace,
    WorkspaceMembership,
)
from packages.control_plane.repositories import SqlAlchemyTenantRepository
from packages.control_plane.services import TenantService
from packages.core.config.settings import get_settings
from packages.core.database import create_database
from packages.core.errors.exceptions import AgentHubError
from packages.core.execution_context.models import PrincipalContext

TEST_DATABASE_URL = os.environ.get("AGENTHUB_TEST_DATABASE_URL", "").strip()
pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(
        not TEST_DATABASE_URL,
        reason="Set AGENTHUB_TEST_DATABASE_URL to run member PostgreSQL tests.",
    ),
]


def _async_database_url(database_url: str) -> str:
    if database_url.startswith("postgresql://"):
        return database_url.replace("postgresql://", "postgresql+asyncpg://", 1)
    if database_url.startswith("postgres://"):
        return database_url.replace("postgres://", "postgresql+asyncpg://", 1)
    return database_url


@pytest.fixture(scope="session")
def migrated_database() -> None:
    previous = os.environ.get("AGENTHUB_DATABASE_URL")
    os.environ["AGENTHUB_DATABASE_URL"] = TEST_DATABASE_URL
    get_settings.cache_clear()
    try:
        command.upgrade(Config(str(Path("alembic.ini"))), "head")
        yield
    finally:
        if previous is None:
            os.environ.pop("AGENTHUB_DATABASE_URL", None)
        else:
            os.environ["AGENTHUB_DATABASE_URL"] = previous
        get_settings.cache_clear()


@pytest_asyncio.fixture
async def db_resources(
    migrated_database: None,
) -> AsyncIterator[tuple[AsyncEngine, async_sessionmaker[AsyncSession]]]:
    del migrated_database
    engine, factory = create_database(_async_database_url(TEST_DATABASE_URL))
    try:
        yield engine, factory
    finally:
        await engine.dispose()


@pytest_asyncio.fixture
async def member_fixture(
    db_resources: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
) -> dict[str, UUID | PrincipalContext]:
    _, factory = db_resources
    admin_id = uuid4()
    target_id = uuid4()
    async with factory() as session:
        admin = User(
            id=admin_id,
            email=f"{admin_id}@example.test",
            normalized_email=f"{admin_id}@example.test",
            password_hash="synthetic",
        )
        target = User(
            id=target_id,
            email=f"{target_id}@example.test",
            normalized_email=f"{target_id}@example.test",
            password_hash="synthetic",
        )
        session.add_all([admin, target])
        await session.flush()
        organization = Organization(
            id=uuid4(),
            name="Synthetic member governance",
            created_by=admin_id,
        )
        session.add(organization)
        await session.flush()
        session.add_all(
            [
                OrganizationMembership(
                    organization_id=organization.id,
                    user_id=admin_id,
                    role="ADMIN",
                ),
                OrganizationMembership(
                    organization_id=organization.id,
                    user_id=target_id,
                    role="MEMBER",
                ),
            ]
        )
        workspace = Workspace(
            id=uuid4(),
            organization_id=organization.id,
            name="Synthetic member workspace",
        )
        session.add(workspace)
        await session.commit()
    return {
        "organization_id": organization.id,
        "workspace_id": workspace.id,
        "admin_id": admin_id,
        "target_id": target_id,
        "principal": PrincipalContext(
            request_id=f"member-test-{uuid4()}",
            trace_id=f"member-test-{uuid4()}",
            user_id=str(admin_id),
        ),
    }


def _gate_next_organization_membership_lock(
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[asyncio.Event, asyncio.Event]:
    original = SqlAlchemyTenantRepository.get_organization_memberships_for_update
    locked = asyncio.Event()
    release = asyncio.Event()
    call_count = 0

    async def gated(
        repository: SqlAlchemyTenantRepository, organization_id: UUID
    ) -> list[OrganizationMembership]:
        nonlocal call_count
        rows = await original(repository, organization_id)
        call_count += 1
        if call_count == 1:
            locked.set()
            await release.wait()
        return rows

    monkeypatch.setattr(
        SqlAlchemyTenantRepository,
        "get_organization_memberships_for_update",
        gated,
    )
    return locked, release


async def _audit_rows(
    factory: async_sessionmaker[AsyncSession], organization_id: UUID
) -> list[AuditLog]:
    async with factory() as session:
        return list(
            (
                await session.scalars(
                    select(AuditLog)
                    .where(AuditLog.organization_id == organization_id)
                    .order_by(AuditLog.created_at, AuditLog.id)
                )
            ).all()
        )


@pytest.mark.asyncio
async def test_database_accepts_new_workspace_roles_and_rejects_cross_org_guard(
    db_resources: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
) -> None:
    _, factory = db_resources
    admin_id = uuid4()
    target_id = uuid4()
    async with factory() as session:
        admin = User(
            id=admin_id,
            email=f"{admin_id}@example.test",
            normalized_email=f"{admin_id}@example.test",
            password_hash="synthetic",
        )
        target = User(
            id=target_id,
            email=f"{target_id}@example.test",
            normalized_email=f"{target_id}@example.test",
            password_hash="synthetic",
        )
        session.add_all([admin, target])
        await session.flush()
        member_organization = Organization(
            id=uuid4(), name="Member organization", created_by=admin_id
        )
        foreign_organization = Organization(
            id=uuid4(), name="Foreign organization", created_by=admin_id
        )
        session.add_all([member_organization, foreign_organization])
        await session.flush()
        session.add(
            OrganizationMembership(
                organization_id=member_organization.id,
                user_id=admin_id,
                role="ADMIN",
            )
        )
        session.add(
            OrganizationMembership(
                organization_id=foreign_organization.id,
                user_id=target_id,
                role="MEMBER",
            )
        )
        workspace = Workspace(
            id=uuid4(),
            organization_id=member_organization.id,
            name="Guarded workspace",
        )
        workspace_id = workspace.id
        session.add(workspace)
        await session.commit()

        for role in ("APPROVER", "RECONCILER", "RELEASE_MANAGER"):
            membership = WorkspaceMembership(
                workspace_id=workspace_id,
                user_id=admin_id,
                role=role,
            )
            session.add(membership)
            await session.flush()
            await session.delete(membership)
            await session.flush()

        session.add(
            WorkspaceMembership(
                workspace_id=workspace_id,
                user_id=target_id,
                role="APPROVER",
            )
        )
        with pytest.raises(IntegrityError):
            await session.flush()
        await session.rollback()

        invalid = WorkspaceMembership(
            workspace_id=workspace_id,
            user_id=admin_id,
            role="UNKNOWN_ROLE",
        )
        session.add(invalid)
        with pytest.raises(IntegrityError):
            await session.flush()
        await session.rollback()


@pytest.mark.asyncio
async def test_database_fk_covers_both_workspace_insert_and_org_revoke_commit_orders(
    db_resources: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
) -> None:
    _, factory = db_resources
    admin_id = uuid4()
    target_id = uuid4()
    async with factory() as session:
        admin = User(
            id=admin_id,
            email=f"{admin_id}@example.test",
            normalized_email=f"{admin_id}@example.test",
            password_hash="synthetic",
        )
        target = User(
            id=target_id,
            email=f"{target_id}@example.test",
            normalized_email=f"{target_id}@example.test",
            password_hash="synthetic",
        )
        session.add_all([admin, target])
        await session.flush()
        organization = Organization(
            id=uuid4(), name="FK order organization", created_by=admin_id
        )
        session.add(organization)
        await session.flush()
        session.add_all(
            [
                OrganizationMembership(
                    organization_id=organization.id,
                    user_id=admin_id,
                    role="ADMIN",
                ),
                OrganizationMembership(
                    organization_id=organization.id,
                    user_id=target_id,
                    role="MEMBER",
                ),
            ]
        )
        workspace = Workspace(
            id=uuid4(),
            organization_id=organization.id,
            name="FK order workspace",
        )
        session.add(workspace)
        await session.commit()

    async def delete_org_membership() -> None:
        async with factory() as session:
            async with session.begin():
                membership = await session.get(
                    OrganizationMembership, (organization.id, target_id)
                )
                assert membership is not None
                await session.delete(membership)
                await session.flush()

    async with factory() as insert_session:
        async with insert_session.begin():
            insert_session.add(
                WorkspaceMembership(
                    workspace_id=workspace.id,
                    user_id=target_id,
                    role="APPROVER",
                )
            )
            await insert_session.flush()
            delete_task = asyncio.create_task(delete_org_membership())
            await asyncio.sleep(0.05)
            assert not delete_task.done()
    await asyncio.wait_for(delete_task, timeout=5)

    async with factory() as session:
        remaining = await session.scalar(
            select(WorkspaceMembership).where(
                WorkspaceMembership.workspace_id == workspace.id,
                WorkspaceMembership.user_id == target_id,
            )
        )
        assert remaining is None
        session.add(
            OrganizationMembership(
                organization_id=organization.id,
                user_id=target_id,
                role="MEMBER",
            )
        )
        await session.commit()

    deleted = asyncio.Event()
    finish_delete = asyncio.Event()

    async def hold_org_membership_delete() -> None:
        async with factory() as session:
            async with session.begin():
                membership = await session.get(
                    OrganizationMembership, (organization.id, target_id)
                )
                assert membership is not None
                await session.delete(membership)
                await session.flush()
                deleted.set()
                await finish_delete.wait()

    async def insert_workspace_membership() -> None:
        async with factory() as session:
            async with session.begin():
                session.add(
                    WorkspaceMembership(
                        workspace_id=workspace.id,
                        user_id=target_id,
                        role="RECONCILER",
                    )
                )
                await session.flush()

    delete_task = asyncio.create_task(hold_org_membership_delete())
    await asyncio.wait_for(deleted.wait(), timeout=5)
    insert_task = asyncio.create_task(insert_workspace_membership())
    await asyncio.sleep(0.05)
    assert not insert_task.done()
    finish_delete.set()
    await asyncio.wait_for(delete_task, timeout=5)
    with pytest.raises(IntegrityError):
        await asyncio.wait_for(insert_task, timeout=5)

    async with factory() as session:
        remaining = await session.scalar(
            select(WorkspaceMembership).where(
                WorkspaceMembership.workspace_id == workspace.id,
                WorkspaceMembership.user_id == target_id,
            )
        )
        assert remaining is None


@pytest.mark.asyncio
async def test_migration_removes_only_historical_workspace_orphans(
) -> None:
    schema_name = f"m1_member_migration_{uuid4().hex}"
    base_url = make_url(_async_database_url(TEST_DATABASE_URL))
    schema_url = base_url.set(
        query={**base_url.query, "options": f"-csearch_path={schema_name}"}
    )
    sync_schema_url = schema_url.set(drivername="postgresql+psycopg")
    base_engine = create_engine(base_url.set(drivername="postgresql+psycopg"))
    schema_engine = create_engine(sync_schema_url)
    previous = os.environ.get("AGENTHUB_DATABASE_URL")
    orphan_user_id = uuid4()
    valid_user_id = uuid4()
    owner_id = uuid4()
    organization_id = uuid4()
    workspace_id = uuid4()
    with base_engine.begin() as connection:
        connection.exec_driver_sql(f'CREATE SCHEMA "{schema_name}"')
    try:
        os.environ["AGENTHUB_DATABASE_URL"] = schema_url.render_as_string(
            hide_password=False
        )
        get_settings.cache_clear()
        config = Config(str(Path("alembic.ini")))
        command.upgrade(config, "0081_fact_verification")
        with schema_engine.begin() as connection:
            for user_id in (owner_id, orphan_user_id, valid_user_id):
                connection.execute(
                    text(
                        """
                        INSERT INTO users
                          (id, email, normalized_email, password_hash)
                        VALUES
                          (:id, :email, :normalized_email, 'synthetic')
                        """
                    ),
                    {
                        "id": user_id,
                        "email": f"{user_id}@example.test",
                        "normalized_email": f"{user_id}@example.test",
                    },
                )
            connection.execute(
                text(
                    """
                    INSERT INTO organizations (id, name, created_by)
                    VALUES (:id, 'Historical orphan migration', :created_by)
                    """
                ),
                {"id": organization_id, "created_by": owner_id},
            )
            connection.execute(
                text(
                    """
                    INSERT INTO organization_memberships
                      (organization_id, user_id, role)
                    VALUES
                      (:organization_id, :owner_id, 'ADMIN'),
                      (:organization_id, :valid_user_id, 'MEMBER')
                    """
                ),
                {
                    "organization_id": organization_id,
                    "owner_id": owner_id,
                    "valid_user_id": valid_user_id,
                },
            )
            connection.execute(
                text(
                    """
                    INSERT INTO workspaces (id, organization_id, name)
                    VALUES (:id, :organization_id, 'Historical orphan workspace')
                    """
                ),
                {"id": workspace_id, "organization_id": organization_id},
            )
            connection.execute(
                text(
                    """
                    INSERT INTO workspace_memberships (workspace_id, user_id, role)
                    VALUES
                      (:workspace_id, :orphan_user_id, 'VIEWER'),
                      (:workspace_id, :valid_user_id, 'DEVELOPER')
                    """
                ),
                {
                    "workspace_id": workspace_id,
                    "orphan_user_id": orphan_user_id,
                    "valid_user_id": valid_user_id,
                },
            )
        command.upgrade(config, "head")
        with schema_engine.connect() as connection:
            orphan = connection.execute(
                text(
                    """
                    SELECT user_id
                    FROM workspace_memberships
                    WHERE workspace_id = :workspace_id AND user_id = :user_id
                    """
                ),
                {"workspace_id": workspace_id, "user_id": orphan_user_id},
            ).scalar_one_or_none()
            valid = connection.execute(
                text(
                    """
                    SELECT organization_id
                    FROM workspace_memberships
                    WHERE workspace_id = :workspace_id AND user_id = :user_id
                    """
                ),
                {"workspace_id": workspace_id, "user_id": valid_user_id},
            ).scalar_one_or_none()
            assert orphan is None
            assert valid == organization_id
            constraints = set(
                connection.execute(
                    text(
                        """
                        SELECT conname
                        FROM pg_constraint
                        WHERE connamespace = CAST(:schema_name AS regnamespace)
                        """
                    ),
                    {"schema_name": schema_name},
                ).scalars()
            )
            assert {
                "fk_workspace_membership_workspace_organization",
                "fk_workspace_membership_organization_member",
            } <= constraints
    finally:
        schema_engine.dispose()
        if previous is None:
            os.environ.pop("AGENTHUB_DATABASE_URL", None)
        else:
            os.environ["AGENTHUB_DATABASE_URL"] = previous
        get_settings.cache_clear()
        with base_engine.begin() as connection:
            connection.exec_driver_sql(f'DROP SCHEMA IF EXISTS "{schema_name}" CASCADE')
        base_engine.dispose()


@pytest.mark.asyncio
async def test_workspace_add_wins_then_org_revoke_cleans_target_and_audits_once(
    db_resources: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
    member_fixture: dict[str, UUID | PrincipalContext],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, factory = db_resources
    locked, release = _gate_next_organization_membership_lock(monkeypatch)
    service = TenantService()

    async def add_member() -> WorkspaceMembership:
        async with factory() as session:
            return await service.add_workspace_member(
                session,
                principal=member_fixture["principal"],
                workspace_id=member_fixture["workspace_id"],
                user_id=member_fixture["target_id"],
                role="APPROVER",
            )

    async def revoke_member() -> None:
        async with factory() as session:
            await service.remove_organization_member(
                session,
                principal=member_fixture["principal"],
                organization_id=member_fixture["organization_id"],
                target_user_id=member_fixture["target_id"],
            )

    add_task = asyncio.create_task(add_member())
    await asyncio.wait_for(locked.wait(), timeout=5)
    revoke_task = asyncio.create_task(revoke_member())
    await asyncio.sleep(0.05)
    assert not revoke_task.done()
    release.set()
    added, _ = await asyncio.gather(add_task, revoke_task)
    assert added.role == "APPROVER"

    async with factory() as session:
        rows = list(
            (
                await session.scalars(
                    select(WorkspaceMembership).where(
                        WorkspaceMembership.workspace_id == member_fixture["workspace_id"],
                        WorkspaceMembership.user_id == member_fixture["target_id"],
                    )
                )
            ).all()
        )
    assert rows == []
    audits = await _audit_rows(factory, member_fixture["organization_id"])
    actions = [entry.action for entry in audits]
    assert actions.count("workspace_member_add") == 1
    assert actions.count("organization_member_remove") == 1
    add_audit = next(entry for entry in audits if entry.action == "workspace_member_add")
    remove_audit = next(
        entry for entry in audits if entry.action == "organization_member_remove"
    )
    assert add_audit.safe_metadata == {
        "role": "APPROVER",
        "before_role": None,
        "after_role": "APPROVER",
    }
    assert remove_audit.safe_metadata["before_role"] == "MEMBER"
    assert remove_audit.safe_metadata["after_role"] is None


@pytest.mark.asyncio
async def test_org_revoke_wins_and_concurrent_workspace_add_writes_no_role_audit(
    db_resources: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
    member_fixture: dict[str, UUID | PrincipalContext],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, factory = db_resources
    locked, release = _gate_next_organization_membership_lock(monkeypatch)
    service = TenantService()

    async def add_member() -> str:
        async with factory() as session:
            try:
                await service.add_workspace_member(
                    session,
                    principal=member_fixture["principal"],
                    workspace_id=member_fixture["workspace_id"],
                    user_id=member_fixture["target_id"],
                    role="RECONCILER",
                )
            except AgentHubError as exc:
                return exc.code
        return "ADDED"

    async def revoke_member() -> None:
        async with factory() as session:
            await service.remove_organization_member(
                session,
                principal=member_fixture["principal"],
                organization_id=member_fixture["organization_id"],
                target_user_id=member_fixture["target_id"],
            )

    revoke_task = asyncio.create_task(revoke_member())
    await asyncio.wait_for(locked.wait(), timeout=5)
    add_task = asyncio.create_task(add_member())
    await asyncio.sleep(0.05)
    assert not add_task.done()
    release.set()
    _, result = await asyncio.gather(revoke_task, add_task)
    assert result == "USER_NOT_IN_ORGANIZATION"

    async with factory() as session:
        rows = list(
            (
                await session.scalars(
                    select(WorkspaceMembership).where(
                        WorkspaceMembership.workspace_id == member_fixture["workspace_id"],
                        WorkspaceMembership.user_id == member_fixture["target_id"],
                    )
                )
            ).all()
        )
    assert rows == []
    audits = await _audit_rows(factory, member_fixture["organization_id"])
    assert [entry.action for entry in audits].count("workspace_member_add") == 0
    assert [entry.action for entry in audits].count("organization_member_remove") == 1


@pytest.mark.asyncio
async def test_actor_demotion_wins_and_queued_workspace_update_has_no_success_audit(
    db_resources: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
    member_fixture: dict[str, UUID | PrincipalContext],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, factory = db_resources
    service = TenantService()
    async with factory() as session:
        session.add_all(
            [
                WorkspaceMembership(
                    workspace_id=member_fixture["workspace_id"],
                    user_id=member_fixture["admin_id"],
                    role="DEVELOPER",
                ),
                WorkspaceMembership(
                    workspace_id=member_fixture["workspace_id"],
                    user_id=member_fixture["target_id"],
                    role="VIEWER",
                ),
            ]
        )
        await session.commit()

    locked, release = _gate_next_organization_membership_lock(monkeypatch)

    async def demote_actor() -> None:
        async with factory() as session:
            await service.change_organization_member_role(
                session,
                principal=member_fixture["principal"],
                organization_id=member_fixture["organization_id"],
                target_user_id=member_fixture["admin_id"],
                new_role="MEMBER",
            )

    async def update_member() -> str:
        async with factory() as session:
            try:
                await service.update_workspace_member(
                    session,
                    principal=member_fixture["principal"],
                    workspace_id=member_fixture["workspace_id"],
                    user_id=member_fixture["target_id"],
                    role="APPROVER",
                )
            except AgentHubError as exc:
                return exc.code
        return "UPDATED"

    demote_task = asyncio.create_task(demote_actor())
    await asyncio.wait_for(locked.wait(), timeout=5)
    update_task = asyncio.create_task(update_member())
    await asyncio.sleep(0.05)
    assert not update_task.done()
    release.set()
    _, result = await asyncio.gather(demote_task, update_task)
    assert result == "FORBIDDEN"

    async with factory() as session:
        membership = await session.get(
            WorkspaceMembership,
            (member_fixture["workspace_id"], member_fixture["target_id"]),
        )
        assert membership is not None
        assert membership.role == "VIEWER"
    audits = await _audit_rows(factory, member_fixture["organization_id"])
    assert [entry.action for entry in audits].count("workspace_member_update") == 0
    denied = [entry for entry in audits if entry.action == "authorization_denied"]
    assert len(denied) == 1
    assert denied[0].safe_metadata == {"operation": "workspace_member_update"}


@pytest.mark.asyncio
async def test_update_before_revoke_records_both_roles_and_rejoin_keeps_no_old_role(
    db_resources: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
    member_fixture: dict[str, UUID | PrincipalContext],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, factory = db_resources
    service = TenantService()
    async with factory() as session:
        session.add(
            WorkspaceMembership(
                workspace_id=member_fixture["workspace_id"],
                user_id=member_fixture["target_id"],
                role="VIEWER",
            )
        )
        await session.commit()

    locked, release = _gate_next_organization_membership_lock(monkeypatch)

    async def update_member() -> WorkspaceMembership:
        async with factory() as session:
            return await service.update_workspace_member(
                session,
                principal=member_fixture["principal"],
                workspace_id=member_fixture["workspace_id"],
                user_id=member_fixture["target_id"],
                role="RELEASE_MANAGER",
            )

    async def revoke_member() -> None:
        async with factory() as session:
            await service.remove_organization_member(
                session,
                principal=member_fixture["principal"],
                organization_id=member_fixture["organization_id"],
                target_user_id=member_fixture["target_id"],
            )

    update_task = asyncio.create_task(update_member())
    await asyncio.wait_for(locked.wait(), timeout=5)
    revoke_task = asyncio.create_task(revoke_member())
    await asyncio.sleep(0.05)
    assert not revoke_task.done()
    release.set()
    updated, _ = await asyncio.gather(update_task, revoke_task)
    assert updated.role == "RELEASE_MANAGER"

    audits = await _audit_rows(factory, member_fixture["organization_id"])
    update_audit = next(entry for entry in audits if entry.action == "workspace_member_update")
    remove_audit = next(
        entry for entry in audits if entry.action == "organization_member_remove"
    )
    assert update_audit.safe_metadata == {
        "role": "RELEASE_MANAGER",
        "before_role": "VIEWER",
        "after_role": "RELEASE_MANAGER",
    }
    assert remove_audit.safe_metadata["before_role"] == "MEMBER"
    assert remove_audit.safe_metadata["after_role"] is None

    async with factory() as session:
        await service.add_organization_member(
            session,
            principal=member_fixture["principal"],
            organization_id=member_fixture["organization_id"],
            user_id=member_fixture["target_id"],
            role="MEMBER",
        )
    async with factory() as session:
        recipient = PrincipalContext(
            request_id=f"accept-{uuid4()}",
            trace_id=f"accept-{uuid4()}",
            user_id=str(member_fixture["target_id"]),
        )
        [(invite, _)] = await service.list_organization_invitations(session, principal=recipient)
        await service.accept_organization_invitation(
            session, principal=recipient, invitation_id=invite.id
        )
    async with factory() as session:
        with pytest.raises(AgentHubError) as denied:
            await service.get_workspace_access(
                session,
                principal=PrincipalContext(
                    request_id=f"rejoin-{uuid4()}",
                    trace_id=f"rejoin-{uuid4()}",
                    user_id=str(member_fixture["target_id"]),
                ),
                workspace_id=member_fixture["workspace_id"],
            )
    assert denied.value.code == "RESOURCE_NOT_FOUND"
