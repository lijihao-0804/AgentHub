"""Check nominated accounts without impersonating them or listing membership details."""

from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from packages.control_plane.models import (
    OrganizationMembership,
    User,
    Workspace,
    WorkspaceMembership,
)
from packages.control_plane.rbac import EVALUATION_MANAGE, resolve_permissions


async def _eligible(session: AsyncSession, workspace_id: UUID, nominees: set[UUID]) -> bool:
    """Re-read current roles, serializing with revocation through transaction end."""
    if not nominees:
        return False
    org = OrganizationMembership
    member = WorkspaceMembership
    seats = await session.execute(
        select(org.user_id, org.role, Workspace.organization_id)
        .select_from(Workspace)
        .join(org, org.organization_id == Workspace.organization_id)
        .join(User, User.id == org.user_id)
        .where(Workspace.id == workspace_id, User.is_active.is_(True), org.user_id.in_(nominees))
        .order_by(org.user_id)
        .with_for_update(read=True)
    )
    roles = seats.all()
    if {user_id for user_id, _, _ in roles} != nominees:
        return False
    # A workspace row is optional for org administrators. A nullable side of
    # an outer join cannot be locked with FOR SHARE on PostgreSQL.
    workspace_roles = await session.execute(
        select(member.user_id, member.role)
        .where(
            member.organization_id == roles[0][2],
            member.workspace_id == workspace_id,
            member.user_id.in_(nominees),
        )
        .order_by(member.user_id)
        .with_for_update(read=True)
    )
    by_user = dict(workspace_roles.all())
    return all(
        EVALUATION_MANAGE in resolve_permissions(role, by_user.get(user_id))
        for user_id, role, _ in roles
    )


async def can_assign_evaluation_panel(
    session: AsyncSession, workspace_id: UUID, nominees: set[UUID]
) -> bool:
    """Nomination is not an access grant. Each packet must check the actor again."""
    return await _eligible(session, workspace_id, nominees)


async def lock_panel_manager(session: AsyncSession, workspace_id: UUID, actor: UUID) -> bool:
    return await _eligible(session, workspace_id, {actor})
