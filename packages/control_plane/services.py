from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from uuid import UUID

from sqlalchemy import and_, delete, literal, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from packages.control_plane.audit import append_audit
from packages.control_plane.denial_audit import record_denial
from packages.control_plane.enums import OrganizationRole, WorkspaceRole
from packages.control_plane.models import (
    Organization,
    OrganizationMembership,
    User,
    Workspace,
    WorkspaceMembership,
)
from packages.control_plane.organization_invitations import OrganizationInvitation
from packages.control_plane.rbac import (
    WORKSPACE_ADMIN,
    WORKSPACE_READ,
    ensure_not_last_owner,
    has_permission,
    resolve_permissions,
)
from packages.control_plane.repositories import SqlAlchemyTenantRepository
from packages.control_plane.repository_contracts import TenantRepository
from packages.core import workspace_rls
from packages.core.errors.exceptions import AgentHubError
from packages.core.execution_context.models import (
    OrganizationContext,
    PrincipalContext,
    WorkspaceExecutionContext,
)


@dataclass(frozen=True)
class WorkspaceAccess:
    workspace: Workspace
    context: WorkspaceExecutionContext


@dataclass(frozen=True)
class WorkspaceMember:
    user_id: UUID
    email: str
    role: str


class TenantService:
    @classmethod
    async def _active_user_id(cls, session: AsyncSession, principal: PrincipalContext) -> UUID:
        user_id = cls._user_id(principal)
        # A worker may still have the previously active User in its identity map.
        if not await session.scalar(select(User.is_active).where(User.id == user_id)):
            raise AgentHubError("AUTHENTICATION_REQUIRED", "Authentication is required.", 401)
        return user_id

    async def create_organization(
        self,
        session: AsyncSession,
        *,
        principal: PrincipalContext,
        name: str,
    ) -> Organization:
        user_id = await self._active_user_id(session, principal)
        organization = Organization(name=name.strip(), created_by=user_id)
        session.add(organization)
        await session.flush()
        session.add(
            OrganizationMembership(
                organization_id=organization.id,
                user_id=user_id,
                role=OrganizationRole.OWNER,
            )
        )
        append_audit(
            session,
            action="organization_create",
            resource_type="organization",
            resource_id=str(organization.id),
            request_id=principal.request_id,
            actor_user_id=user_id,
            organization_id=organization.id,
            safe_metadata={"outcome": "success"},
        )
        try:
            await session.commit()
        except IntegrityError as exc:
            await session.rollback()
            raise AgentHubError(
                "ORGANIZATION_CREATE_FAILED", "Organization could not be created.", 409
            ) from exc
        return organization

    async def list_organizations(
        self, session: AsyncSession, *, principal: PrincipalContext
    ) -> list[tuple[Organization, str]]:
        tenant: TenantRepository = SqlAlchemyTenantRepository(session)
        return await tenant.list_organizations(await self._active_user_id(session, principal))

    async def list_organization_members(
        self,
        session: AsyncSession,
        *,
        principal: PrincipalContext,
        organization_id: UUID,
    ) -> list[tuple[OrganizationMembership, User]]:
        await self._require_organization_admin(
            session, principal, organization_id, "organization_member_list"
        )
        tenant: TenantRepository = SqlAlchemyTenantRepository(session)
        return await tenant.list_organization_members(organization_id)

    async def add_organization_member(
        self,
        session: AsyncSession,
        *,
        principal: PrincipalContext,
        organization_id: UUID,
        user_id: UUID,
        role: str,
    ) -> None:
        """Request an invitation without revealing whether a recipient exists."""
        if role not in set(OrganizationRole):
            raise AgentHubError("INVALID_ORGANIZATION_ROLE", "Organization role is invalid.", 422)
        memberships = await self._lock_organization_memberships(
            session, organization_id, principal, operation="organization_member_add"
        )
        actor = self._find_membership(memberships, self._user_id(principal))
        if actor.role == OrganizationRole.ADMIN and role == OrganizationRole.OWNER:
            await self._deny(
                session,
                principal=principal,
                resource_type="organization_membership",
                resource_id=f"{organization_id}:{user_id}",
                organization_id=organization_id,
                operation="organization_member_add_owner",
                status_code=403,
            )
        # The organization membership locks serialize replacement and acceptance.
        # Replacing an invitation invalidates the previous role and confirmation ID.
        if self._find_membership(memberships, user_id, required=False) is None:
            await session.execute(
                delete(OrganizationInvitation).where(
                    OrganizationInvitation.organization_id == organization_id,
                    OrganizationInvitation.user_id == user_id,
                )
            )
            active = await session.scalar(
                select(User.is_active).where(User.id == user_id).with_for_update(read=True)
            )
            if active:
                session.add(
                    OrganizationInvitation(
                        organization_id=organization_id,
                        inviter_id=self._user_id(principal),
                        user_id=user_id,
                        role=role,
                        expires_at=datetime.now(UTC) + timedelta(days=7),
                    )
                )
        append_audit(
            session,
            action="organization_invitation_request",
            resource_type="organization",
            resource_id=str(organization_id),
            request_id=principal.request_id,
            actor_user_id=self._user_id(principal),
            organization_id=organization_id,
            safe_metadata={"role": role},
        )
        await session.commit()

    async def list_organization_invitations(
        self, session: AsyncSession, *, principal: PrincipalContext
    ) -> list[tuple[OrganizationInvitation, str]]:
        user_id = await self._active_user_id(session, principal)
        result = await session.execute(
            select(OrganizationInvitation, Organization.name)
            .join(Organization, Organization.id == OrganizationInvitation.organization_id)
            .where(
                OrganizationInvitation.user_id == user_id,
                OrganizationInvitation.expires_at > datetime.now(UTC),
            )
            .order_by(OrganizationInvitation.expires_at, OrganizationInvitation.id)
        )
        return [(invite, name) for invite, name in result]

    async def accept_organization_invitation(
        self, session: AsyncSession, *, principal: PrincipalContext, invitation_id: UUID
    ) -> OrganizationMembership:
        user_id = self._user_id(principal)
        invitation = select(OrganizationInvitation).where(
            OrganizationInvitation.id == invitation_id,
            OrganizationInvitation.user_id == user_id,
        )
        # Never lock another organization's members based on a client-supplied org ID.
        organization_id = await session.scalar(
            invitation.with_only_columns(OrganizationInvitation.organization_id)
        )
        if organization_id is None:
            raise AgentHubError("RESOURCE_NOT_FOUND", "Resource was not found.", 404)
        memberships = await SqlAlchemyTenantRepository(
            session
        ).get_organization_memberships_for_update(organization_id)
        pending = await session.scalar(
            invitation.where(OrganizationInvitation.expires_at > datetime.now(UTC))
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if pending is None:
            raise AgentHubError("RESOURCE_NOT_FOUND", "Resource was not found.", 404)
        # Revalidate both people and the authority to grant this exact role.
        active = set(
            await session.scalars(
                select(User.id)
                .where(User.id.in_([user_id, pending.inviter_id]), User.is_active.is_(True))
                .order_by(User.id)
                .with_for_update(read=True)
            )
        )
        inviter_role = await session.scalar(
            select(OrganizationMembership.role).where(
                OrganizationMembership.organization_id == organization_id,
                OrganizationMembership.user_id == pending.inviter_id,
            )
        )
        role = pending.role
        if (
            active != {user_id, pending.inviter_id}
            or not (
                inviter_role == OrganizationRole.OWNER
                or (inviter_role == OrganizationRole.ADMIN and role != OrganizationRole.OWNER)
            )
            or self._find_membership(memberships, user_id, required=False) is not None
        ):
            raise AgentHubError("RESOURCE_NOT_FOUND", "Resource was not found.", 404)
        await session.delete(pending)
        membership = OrganizationMembership(
            organization_id=organization_id,
            user_id=user_id,
            role=role,
        )
        session.add(membership)
        try:
            await session.flush()
        except IntegrityError as exc:
            await session.rollback()
            raise AgentHubError(
                "ORGANIZATION_MEMBER_EXISTS", "User is already an organization member.", 409
            ) from exc
        append_audit(
            session,
            action="organization_member_add",
            resource_type="organization_membership",
            resource_id=f"{organization_id}:{user_id}",
            request_id=principal.request_id,
            actor_user_id=self._user_id(principal),
            organization_id=organization_id,
            safe_metadata={"role": role, "before_role": None, "after_role": role},
        )
        await session.commit()
        return membership

    async def create_workspace(
        self,
        session: AsyncSession,
        *,
        principal: PrincipalContext,
        organization_id: UUID,
        name: str,
    ) -> Workspace:
        organization, membership = await self._get_organization_access(
            session, principal, organization_id, "workspace_create"
        )
        if membership.role not in {OrganizationRole.OWNER, OrganizationRole.ADMIN}:
            await self._deny(
                session,
                principal=principal,
                resource_type="organization",
                resource_id=str(organization_id),
                organization_id=organization.id,
                operation="workspace_create",
                status_code=403,
            )
        user_id = self._user_id(principal)
        workspace = Workspace(organization_id=organization_id, name=name.strip())
        session.add(workspace)
        await session.flush()
        append_audit(
            session,
            action="workspace_create",
            resource_type="workspace",
            resource_id=str(workspace.id),
            request_id=principal.request_id,
            actor_user_id=user_id,
            organization_id=organization_id,
            workspace_id=workspace.id,
            safe_metadata={"outcome": "success"},
        )
        await session.commit()
        return workspace

    async def list_workspaces(
        self, session: AsyncSession, *, principal: PrincipalContext
    ) -> list[Workspace]:
        user_id = await self._active_user_id(session, principal)
        await workspace_rls.bind_principal(session, principal)
        return await SqlAlchemyTenantRepository(session).list_workspaces(user_id)

    async def get_workspace_access(
        self,
        session: AsyncSession,
        *,
        principal: PrincipalContext,
        workspace_id: UUID,
    ) -> WorkspaceAccess:
        user_id = await self._active_user_id(session, principal)
        await workspace_rls.bind_principal(session, principal)
        tenant: TenantRepository = SqlAlchemyTenantRepository(session)
        workspace = await tenant.get_workspace(workspace_id)
        if workspace is None:
            await self._deny(
                session,
                principal=principal,
                resource_type="workspace",
                resource_id=str(workspace_id),
                organization_id=None,
                operation="workspace_access",
                status_code=404,
            )
        org_role = await session.scalar(
            select(OrganizationMembership.role).where(
                OrganizationMembership.organization_id == workspace.organization_id,
                OrganizationMembership.user_id == user_id,
            )
        )
        if org_role is None:
            await self._deny(
                session,
                principal=principal,
                resource_type="workspace",
                resource_id=str(workspace_id),
                organization_id=workspace.organization_id,
                workspace_id=workspace_id,
                operation="workspace_access",
                status_code=404,
            )
        if org_role in {OrganizationRole.OWNER, OrganizationRole.ADMIN}:
            workspace_role = None
        else:
            workspace_role = await session.scalar(
                select(WorkspaceMembership.role).where(
                    WorkspaceMembership.workspace_id == workspace_id,
                    WorkspaceMembership.user_id == user_id,
                )
            )
            if workspace_role is None:
                await self._deny(
                    session,
                    principal=principal,
                    resource_type="workspace",
                    resource_id=str(workspace_id),
                    organization_id=workspace.organization_id,
                    workspace_id=workspace_id,
                    operation="workspace_access",
                    status_code=404,
                )
        permissions = resolve_permissions(org_role, workspace_role)
        if not has_permission(permissions, WORKSPACE_READ):
            await self._deny(
                session,
                principal=principal,
                resource_type="workspace",
                resource_id=str(workspace_id),
                organization_id=workspace.organization_id,
                workspace_id=workspace_id,
                operation="workspace_access",
                status_code=404,
            )
        await workspace_rls.bind_membership_workspace(session, workspace_id)
        context = WorkspaceExecutionContext(
            organization=OrganizationContext(
                principal=principal,
                organization_id=str(workspace.organization_id),
                org_role=org_role,
            ),
            workspace_id=str(workspace.id),
            workspace_role=workspace_role,
            permissions=permissions,
        )
        return WorkspaceAccess(workspace=workspace, context=context)

    async def list_workspace_members(
        self,
        session: AsyncSession,
        *,
        principal: PrincipalContext,
        workspace_id: UUID,
    ) -> list[WorkspaceMember]:
        access = await self.get_workspace_access(
            session, principal=principal, workspace_id=workspace_id
        )
        admin = has_permission(access.context.permissions, WORKSPACE_ADMIN)
        # An inherited admin is not an extra workspace assignment. Never load email
        # (including for sorting) when the caller cannot administer this directory.
        inherited = {OrganizationRole.OWNER, OrganizationRole.ADMIN}
        rows = await session.execute(
            select(
                OrganizationMembership.user_id,
                User.email if admin else literal(""),
                OrganizationMembership.role,
                WorkspaceMembership.role,
            )
            .select_from(OrganizationMembership)
            .join(User, User.id == OrganizationMembership.user_id)
            .outerjoin(
                WorkspaceMembership,
                and_(
                    WorkspaceMembership.user_id == OrganizationMembership.user_id,
                    WorkspaceMembership.workspace_id == workspace_id,
                ),
            )
            .where(
                OrganizationMembership.organization_id == access.workspace.organization_id,
                or_(
                    OrganizationMembership.role.in_(inherited),
                    WorkspaceMembership.role.is_not(None),
                ),
            )
            .order_by(User.normalized_email if admin else User.id)
        )
        return [
            WorkspaceMember(uid, email, org if org in inherited else role)
            for uid, email, org, role in rows
        ]

    async def add_workspace_member(
        self,
        session: AsyncSession,
        *,
        principal: PrincipalContext,
        workspace_id: UUID,
        user_id: UUID,
        role: str,
    ) -> WorkspaceMembership:
        if role not in set(WorkspaceRole):
            raise AgentHubError("INVALID_WORKSPACE_ROLE", "Workspace role is invalid.", 422)
        access, organization_memberships = await self._lock_workspace_admin_access(
            session, principal, workspace_id, "workspace_member_add"
        )
        target_org_membership = self._find_membership(
            organization_memberships, user_id, required=False
        )
        existing_membership = await SqlAlchemyTenantRepository(
            session
        ).get_workspace_membership(workspace_id, user_id, for_update=True)
        if existing_membership is not None:
            raise AgentHubError(
                "WORKSPACE_MEMBER_EXISTS", "User is already a workspace member.", 409
            )
        if target_org_membership is None or not await session.scalar(
            select(User.is_active).where(User.id == user_id).with_for_update(read=True)
        ):
            raise AgentHubError("USER_NOT_IN_ORGANIZATION", "User is not in the organization.", 404)
        membership = WorkspaceMembership(
            organization_id=access.workspace.organization_id,
            workspace_id=workspace_id,
            user_id=user_id,
            role=role,
        )
        session.add(membership)
        try:
            await session.flush()
        except IntegrityError as exc:
            await session.rollback()
            raise AgentHubError(
                "WORKSPACE_MEMBER_EXISTS", "User is already a workspace member.", 409
            ) from exc
        append_audit(
            session,
            action="workspace_member_add",
            resource_type="workspace_membership",
            resource_id=f"{workspace_id}:{user_id}",
            request_id=principal.request_id,
            actor_user_id=self._user_id(principal),
            organization_id=access.workspace.organization_id,
            workspace_id=workspace_id,
            safe_metadata={"role": role, "before_role": None, "after_role": role},
        )
        await session.commit()
        return membership

    async def update_workspace_member(
        self,
        session: AsyncSession,
        *,
        principal: PrincipalContext,
        workspace_id: UUID,
        user_id: UUID,
        role: str,
    ) -> WorkspaceMembership:
        if role not in set(WorkspaceRole):
            raise AgentHubError("INVALID_WORKSPACE_ROLE", "Workspace role is invalid.", 422)
        access, _ = await self._lock_workspace_admin_access(
            session, principal, workspace_id, "workspace_member_update"
        )
        membership = await SqlAlchemyTenantRepository(session).get_workspace_membership(
            workspace_id, user_id, for_update=True
        )
        if membership is None:
            raise AgentHubError("RESOURCE_NOT_FOUND", "Resource was not found.", 404)
        before_role = membership.role
        membership.role = role
        append_audit(
            session,
            action="workspace_member_update",
            resource_type="workspace_membership",
            resource_id=f"{workspace_id}:{user_id}",
            request_id=principal.request_id,
            actor_user_id=self._user_id(principal),
            organization_id=access.workspace.organization_id,
            workspace_id=workspace_id,
            safe_metadata={
                "role": role,
                "before_role": before_role,
                "after_role": role,
            },
        )
        await session.commit()
        return membership

    async def remove_workspace_member(
        self,
        session: AsyncSession,
        *,
        principal: PrincipalContext,
        workspace_id: UUID,
        user_id: UUID,
    ) -> None:
        access, _ = await self._lock_workspace_admin_access(
            session, principal, workspace_id, "workspace_member_remove"
        )
        membership = await SqlAlchemyTenantRepository(session).get_workspace_membership(
            workspace_id, user_id, for_update=True
        )
        if membership is None:
            raise AgentHubError("RESOURCE_NOT_FOUND", "Resource was not found.", 404)
        before_role = membership.role
        await session.delete(membership)
        append_audit(
            session,
            action="workspace_member_remove",
            resource_type="workspace_membership",
            resource_id=f"{workspace_id}:{user_id}",
            request_id=principal.request_id,
            actor_user_id=self._user_id(principal),
            organization_id=access.workspace.organization_id,
            workspace_id=workspace_id,
            safe_metadata={
                "outcome": "success",
                "before_role": before_role,
                "after_role": None,
            },
        )
        await session.commit()

    async def change_organization_member_role(
        self,
        session: AsyncSession,
        *,
        principal: PrincipalContext,
        organization_id: UUID,
        target_user_id: UUID,
        new_role: str,
    ) -> OrganizationMembership:
        if new_role not in set(OrganizationRole):
            raise AgentHubError("INVALID_ORGANIZATION_ROLE", "Organization role is invalid.", 422)
        memberships = await self._lock_organization_memberships(
            session, organization_id, principal, operation="organization_member_mutation"
        )
        target = next((item for item in memberships if item.user_id == target_user_id), None)
        if target is None:
            raise AgentHubError("RESOURCE_NOT_FOUND", "Resource was not found.", 404)
        actor = self._find_membership(memberships, self._user_id(principal))
        if actor.role == OrganizationRole.ADMIN and (
            target.role == OrganizationRole.OWNER or new_role == OrganizationRole.OWNER
        ):
            await self._deny(
                session,
                principal=principal,
                resource_type="organization_membership",
                resource_id=f"{organization_id}:{target_user_id}",
                organization_id=organization_id,
                operation="organization_member_update_owner",
                status_code=403,
            )
        await self._check_last_owner(
            session,
            principal=principal,
            organization_id=organization_id,
            target_user_id=target_user_id,
            owner_count=sum(item.role == OrganizationRole.OWNER for item in memberships),
            current_role=target.role if target else "",
            new_role=new_role,
        )
        before_role = target.role
        target.role = new_role
        append_audit(
            session,
            action="organization_member_update",
            resource_type="organization_membership",
            resource_id=f"{organization_id}:{target_user_id}",
            request_id=principal.request_id,
            actor_user_id=self._user_id(principal),
            organization_id=organization_id,
            safe_metadata={
                "role": new_role,
                "before_role": before_role,
                "after_role": new_role,
            },
        )
        await session.commit()
        return target

    async def remove_organization_member(
        self,
        session: AsyncSession,
        *,
        principal: PrincipalContext,
        organization_id: UUID,
        target_user_id: UUID,
    ) -> None:
        await self._active_user_id(session, principal)
        await workspace_rls.bind_principal(session, principal)
        memberships = await self._lock_organization_memberships(
            session, organization_id, principal, operation="organization_member_mutation"
        )
        target = next((item for item in memberships if item.user_id == target_user_id), None)
        if target is None:
            raise AgentHubError("RESOURCE_NOT_FOUND", "Resource was not found.", 404)
        actor = self._find_membership(memberships, self._user_id(principal))
        if actor.role == OrganizationRole.ADMIN and target.role == OrganizationRole.OWNER:
            await self._deny(
                session,
                principal=principal,
                resource_type="organization_membership",
                resource_id=f"{organization_id}:{target_user_id}",
                organization_id=organization_id,
                operation="organization_member_remove_owner",
                status_code=403,
            )
        await self._check_last_owner(
            session,
            principal=principal,
            organization_id=organization_id,
            target_user_id=target_user_id,
            owner_count=sum(item.role == OrganizationRole.OWNER for item in memberships),
            current_role=target.role if target else "",
            new_role=None,
        )
        before_role = target.role
        await session.execute(
            delete(WorkspaceMembership).where(
                WorkspaceMembership.user_id == target_user_id,
                WorkspaceMembership.workspace_id.in_(
                    select(Workspace.id).where(Workspace.organization_id == organization_id)
                ),
            )
        )
        await session.delete(target)
        append_audit(
            session,
            action="organization_member_remove",
            resource_type="organization_membership",
            resource_id=f"{organization_id}:{target_user_id}",
            request_id=principal.request_id,
            actor_user_id=self._user_id(principal),
            organization_id=organization_id,
            safe_metadata={
                "outcome": "success",
                "before_role": before_role,
                "after_role": None,
            },
        )
        await session.commit()

    async def _lock_workspace_admin_access(
        self,
        session: AsyncSession,
        principal: PrincipalContext,
        workspace_id: UUID,
        operation: str,
    ) -> tuple[WorkspaceAccess, list[OrganizationMembership]]:
        await self._active_user_id(session, principal)
        await workspace_rls.bind_principal(session, principal)
        tenant: TenantRepository = SqlAlchemyTenantRepository(session)
        workspace = await tenant.get_workspace(workspace_id)
        if workspace is None:
            await self._deny(
                session,
                principal=principal,
                resource_type="workspace",
                resource_id=str(workspace_id),
                organization_id=None,
                operation=operation,
                status_code=404,
            )
        organization_memberships = await tenant.get_organization_memberships_for_update(
            workspace.organization_id
        )
        actor = self._find_membership(
            organization_memberships, self._user_id(principal), required=False
        )
        if actor is None:
            await self._deny(
                session,
                principal=principal,
                resource_type="workspace",
                resource_id=str(workspace_id),
                organization_id=workspace.organization_id,
                workspace_id=workspace_id,
                operation=operation,
                status_code=404,
            )
        if actor.role in {OrganizationRole.OWNER, OrganizationRole.ADMIN}:
            workspace_role = None
        else:
            membership = await tenant.get_workspace_membership(
                workspace_id,
                self._user_id(principal),
                for_update=True,
            )
            if membership is None:
                await self._deny(
                    session,
                    principal=principal,
                    resource_type="workspace",
                    resource_id=str(workspace_id),
                    organization_id=workspace.organization_id,
                    workspace_id=workspace_id,
                    operation=operation,
                    status_code=404,
                )
            workspace_role = membership.role
        permissions = resolve_permissions(actor.role, workspace_role)
        if not has_permission(permissions, WORKSPACE_ADMIN):
            await self._deny(
                session,
                principal=principal,
                resource_type="workspace",
                resource_id=str(workspace_id),
                organization_id=workspace.organization_id,
                workspace_id=workspace_id,
                operation=operation,
                status_code=403,
            )
        await workspace_rls.bind_membership_workspace(session, workspace_id)
        context = WorkspaceExecutionContext(
            organization=OrganizationContext(
                principal=principal,
                organization_id=str(workspace.organization_id),
                org_role=actor.role,
            ),
            workspace_id=str(workspace.id),
            workspace_role=workspace_role,
            permissions=permissions,
        )
        return WorkspaceAccess(workspace=workspace, context=context), organization_memberships

    async def _require_organization_admin(
        self,
        session: AsyncSession,
        principal: PrincipalContext,
        organization_id: UUID,
        operation: str,
    ) -> OrganizationMembership:
        _, membership = await self._get_organization_access(
            session, principal, organization_id, operation
        )
        if membership.role not in {OrganizationRole.OWNER, OrganizationRole.ADMIN}:
            await self._deny(
                session,
                principal=principal,
                resource_type="organization",
                resource_id=str(organization_id),
                organization_id=organization_id,
                operation=operation,
                status_code=403,
            )
        return membership

    async def _get_organization_access(
        self,
        session: AsyncSession,
        principal: PrincipalContext,
        organization_id: UUID,
        operation: str,
    ) -> tuple[Organization, OrganizationMembership]:
        await self._active_user_id(session, principal)
        organization = await session.get(Organization, organization_id)
        if organization is None:
            await self._deny(
                session,
                principal=principal,
                resource_type="organization",
                resource_id=str(organization_id),
                organization_id=None,
                operation=operation,
                status_code=404,
            )
        membership = await SqlAlchemyTenantRepository(session).get_organization_membership(
            organization_id, self._user_id(principal)
        )
        if membership is None:
            await self._deny(
                session,
                principal=principal,
                resource_type="organization",
                resource_id=str(organization_id),
                organization_id=organization_id,
                operation=operation,
                status_code=404,
            )
        return organization, membership

    async def _lock_organization_memberships(
        self,
        session: AsyncSession,
        organization_id: UUID,
        principal: PrincipalContext,
        *,
        operation: str,
    ) -> list[OrganizationMembership]:
        await self._get_organization_access(session, principal, organization_id, operation)
        memberships = await SqlAlchemyTenantRepository(
            session
        ).get_organization_memberships_for_update(organization_id)
        actor_membership = self._find_membership(
            memberships, self._user_id(principal), required=False
        )
        if actor_membership is None:
            await self._deny(
                session,
                principal=principal,
                resource_type="organization",
                resource_id=str(organization_id),
                organization_id=organization_id,
                operation=operation,
                status_code=404,
            )
        if actor_membership.role not in {OrganizationRole.OWNER, OrganizationRole.ADMIN}:
            await self._deny(
                session,
                principal=principal,
                resource_type="organization",
                resource_id=str(organization_id),
                organization_id=organization_id,
                operation=operation,
                status_code=403,
            )
        return memberships

    @staticmethod
    def _find_membership(
        memberships: list[OrganizationMembership],
        user_id: UUID,
        *,
        required: bool = True,
    ) -> OrganizationMembership | None:
        membership = next((item for item in memberships if item.user_id == user_id), None)
        if membership is None and required:
            raise AgentHubError("AUTHENTICATION_REQUIRED", "Authentication is required.", 401)
        return membership

    async def _check_last_owner(
        self,
        session: AsyncSession,
        *,
        principal: PrincipalContext,
        organization_id: UUID,
        target_user_id: UUID,
        owner_count: int,
        current_role: str,
        new_role: str | None,
    ) -> None:
        try:
            ensure_not_last_owner(owner_count, current_role, new_role)
        except AgentHubError:
            record_denial(
                session,
                action="last_owner_protection",
                resource_type="organization_membership",
                resource_id=f"{organization_id}:{target_user_id}",
                request_id=principal.request_id,
                actor_user_id=self._user_id(principal),
                organization_id=organization_id,
                safe_metadata={"outcome": "denied"},
            )
            raise

    async def _deny(
        self,
        session: AsyncSession,
        *,
        principal: PrincipalContext,
        resource_type: str,
        resource_id: str,
        organization_id: UUID | None,
        operation: str,
        status_code: int,
        workspace_id: UUID | None = None,
    ) -> None:
        record_denial(
            session,
            action="authorization_denied",
            resource_type=resource_type,
            resource_id=resource_id,
            request_id=principal.request_id,
            actor_user_id=self._user_id(principal),
            organization_id=organization_id,
            workspace_id=workspace_id,
            safe_metadata={"operation": operation},
        )
        code = "RESOURCE_NOT_FOUND" if status_code == 404 else "FORBIDDEN"
        message = "Resource was not found." if status_code == 404 else "You do not have permission."
        raise AgentHubError(code, message, status_code)

    @staticmethod
    def _user_id(principal: PrincipalContext) -> UUID:
        if principal.user_id is None:
            raise AgentHubError("AUTHENTICATION_REQUIRED", "Authentication is required.", 401)
        return UUID(str(principal.user_id))
