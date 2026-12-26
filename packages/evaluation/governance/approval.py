"""Server-resolved approval actor for evaluation-only approval cases."""

from __future__ import annotations

from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from packages.control_plane.models import OrganizationMembership, User, Workspace
from packages.control_plane.rbac import APPROVE_ACTION
from packages.control_plane.services import TenantService
from packages.core.errors.exceptions import AgentHubError
from packages.core.execution_context.models import PrincipalContext, WorkspaceExecutionContext
from packages.evaluation.models import EvaluationExperimentRun


class EvaluationApprovalActorProvider:
    """Resolve a real OWNER/ADMIN for ApprovalService; never fabricate permissions."""

    def __init__(self, session_factory: async_sessionmaker[AsyncSession]) -> None:
        self.session_factory = session_factory

    async def context_for(self, run: EvaluationExperimentRun) -> WorkspaceExecutionContext:
        async with self.session_factory() as session:
            if not isinstance(run.created_by, UUID):
                raise AgentHubError(
                    "EVALUATION_APPROVAL_ACTOR_UNAVAILABLE",
                    "The evaluation approval operator is unavailable.",
                    409,
                )
            actor_id = await session.scalar(
                select(OrganizationMembership.user_id)
                .join(
                    Workspace, Workspace.organization_id == OrganizationMembership.organization_id
                )
                .join(User, User.id == OrganizationMembership.user_id)
                .where(
                    Workspace.id == run.workspace_id,
                    User.is_active.is_(True),
                    OrganizationMembership.role.in_({"OWNER", "ADMIN"}),
                    OrganizationMembership.user_id != run.created_by,
                )
                .order_by(OrganizationMembership.role, OrganizationMembership.user_id)
                .limit(1)
            )
            if actor_id is None:
                raise AgentHubError(
                    "EVALUATION_APPROVAL_ACTOR_UNAVAILABLE",
                    "A distinct evaluation approval operator is unavailable.",
                    409,
                )
            principal = PrincipalContext(
                request_id=f"evaluation-approval:{run.id}",
                trace_id=f"evaluation-approval:{run.id}",
                user_id=str(actor_id),
            )
            context = (
                await TenantService().get_workspace_access(
                    session,
                    principal=principal,
                    workspace_id=run.workspace_id,
                )
            ).context
            if (
                context is None
                or context.user_id != str(actor_id)
                or context.workspace_id != str(run.workspace_id)
                or APPROVE_ACTION not in context.permissions
            ):
                raise AgentHubError(
                    "EVALUATION_APPROVAL_ACTOR_UNAVAILABLE",
                    "The evaluation approval operator is unavailable.",
                    409,
                )
            return context


__all__ = ["EvaluationApprovalActorProvider"]
