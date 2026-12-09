from __future__ import annotations

from collections.abc import Iterable

from packages.control_plane.enums import OrganizationRole, WorkspaceRole

ORGANIZATION_MANAGE = "organization_management"
WORKSPACE_ADMIN = "workspace_administration"
WORKSPACE_READ = "workspace_read"
APPROVE_ACTION = "approve_action"
RECONCILE_ACTION = "reconcile_action"
MANAGE_RELEASE = "manage_release"
RUN_ACTION = "run_action"
EVALUATION_READ = "evaluation_read"
EVALUATION_MANAGE = "evaluation_manage"
EVALUATION_RUN = "evaluation_run"
HANDOFF_HANDLE = "handoff_handle"
SUPPORT_RECORDS_READ = "support_records_read"
SUPPORT_RECORDS_MANAGE = "support_records_manage"

WORKSPACE_OPERATIONAL_PERMISSIONS = frozenset(
    {
        "agent_create",
        "agent_edit",
        "agent_run",
        "knowledge_create",
        "knowledge_edit",
        "knowledge_run",
        "tool_create",
        "tool_edit",
        "tool_run",
        RUN_ACTION,
        EVALUATION_READ,
        EVALUATION_MANAGE,
        EVALUATION_RUN,
        HANDOFF_HANDLE,
        SUPPORT_RECORDS_READ,
        SUPPORT_RECORDS_MANAGE,
    }
)
WORKSPACE_ADMIN_PERMISSIONS = frozenset({WORKSPACE_ADMIN}) | WORKSPACE_OPERATIONAL_PERMISSIONS
ORGANIZATION_ADMIN_PERMISSIONS = (
    frozenset(
        {ORGANIZATION_MANAGE, WORKSPACE_READ, APPROVE_ACTION, RECONCILE_ACTION, MANAGE_RELEASE}
    )
    | WORKSPACE_ADMIN_PERMISSIONS
)
DEVELOPER_PERMISSIONS = frozenset({WORKSPACE_READ}) | WORKSPACE_OPERATIONAL_PERMISSIONS
VIEWER_PERMISSIONS = frozenset({WORKSPACE_READ, EVALUATION_READ})
WORKSPACE_ROLE_PERMISSIONS = {
    WorkspaceRole.DEVELOPER: DEVELOPER_PERMISSIONS,
    WorkspaceRole.VIEWER: VIEWER_PERMISSIONS,
    WorkspaceRole.APPROVER: frozenset({WORKSPACE_READ, APPROVE_ACTION}),
    WorkspaceRole.RECONCILER: frozenset({WORKSPACE_READ, RECONCILE_ACTION}),
    WorkspaceRole.RELEASE_MANAGER: VIEWER_PERMISSIONS | {MANAGE_RELEASE},
}


def resolve_permissions(
    organization_role: str,
    workspace_role: str | None,
) -> frozenset[str]:
    """Resolve permissions from server-side membership roles only."""
    if organization_role in {OrganizationRole.OWNER, OrganizationRole.ADMIN}:
        return ORGANIZATION_ADMIN_PERMISSIONS
    if organization_role != OrganizationRole.MEMBER or workspace_role is None:
        return frozenset()
    return WORKSPACE_ROLE_PERMISSIONS.get(workspace_role, frozenset())


def has_permission(permissions: Iterable[str], permission: str) -> bool:
    return permission in permissions


def ensure_not_last_owner(owner_count: int, current_role: str, new_role: str | None) -> None:
    if (
        current_role == OrganizationRole.OWNER
        and new_role != OrganizationRole.OWNER
        and owner_count <= 1
    ):
        from packages.core.errors.exceptions import AgentHubError

        raise AgentHubError(
            "LAST_OWNER_PROTECTION",
            "The last organization owner cannot be removed or downgraded.",
            409,
        )
