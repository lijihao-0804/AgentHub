"""Check nominated accounts without impersonating them or listing membership details."""

from uuid import UUID

from sqlalchemy import and_, select
from sqlalchemy.ext.asyncio import AsyncSession

from packages.control_plane.models import (
    OrganizationMembership,
    User,
    Workspace,
    WorkspaceMembership,
)
from packages.control_plane.rbac import EVALUATION_MANAGE, resolve_permissions


async def can_assign_evaluation_panel(
    session: AsyncSession, workspace_id: UUID, nominees: set[UUID]
) -> bool:
    """Check the same role semantics as workspace access, including implicit org admins.

    This is a point-in-time eligibility check, not a grant. The ordinary actor's
    workspace authorization is still required for every read and every ballot.
    """
    if not nominees:
        return False
    org = OrganizationMembership
    member = WorkspaceMembership
    seats = await session.execute(
        select(org.user_id, org.role, member.role)
        .select_from(Workspace)
        .join(org, org.organization_id == Workspace.organization_id)
        .join(User, User.id == org.user_id)
        .outerjoin(
            member,
            and_(
                member.organization_id == org.organization_id,
                member.workspace_id == Workspace.id,
                member.user_id == org.user_id,
            ),
        )
        .where(Workspace.id == workspace_id, User.is_active.is_(True), org.user_id.in_(nominees))
    )
    return {
        actor
        for actor, org_role, workspace_role in seats
        if EVALUATION_MANAGE in resolve_permissions(org_role, workspace_role)
    } == nominees
