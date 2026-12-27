"""Transactional human handoff lifecycle with fresh server membership checks."""

from datetime import UTC, datetime
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import load_only

from packages.agent_runtime.models import AgentRun
from packages.artifacts.models import Artifact
from packages.artifacts.schemas import SUPPORT_HANDOFF
from packages.artifacts.sources import eligible_run
from packages.control_plane.audit import append_audit
from packages.control_plane.models import (
    OrganizationMembership,
    User,
    Workspace,
    WorkspaceMembership,
)
from packages.control_plane.rbac import (
    HANDOFF_HANDLE,
    WORKSPACE_ADMIN,
    WORKSPACE_READ,
    resolve_permissions,
)
from packages.core.canonical.json_hash import canonical_json_hash
from packages.core.errors.exceptions import AgentHubError
from packages.handoffs.models import HandoffCase
from packages.threads.coach_models import thread_scope
from packages.threads.models import AgentThread

_METADATA = (
    HandoffCase.id,
    HandoffCase.workspace_id,
    HandoffCase.thread_id,
    HandoffCase.source_artifact_id,
    HandoffCase.source_hash,
    HandoffCase.status,
    HandoffCase.version,
    HandoffCase.created_by,
    HandoffCase.assignee_id,
    HandoffCase.claimed_by,
    HandoffCase.closed_by,
    HandoffCase.created_at,
    HandoffCase.updated_at,
    HandoffCase.claimed_at,
    HandoffCase.closed_at,
)


def _case_query():
    # The two workspace FKs alone do not prove the artifact belongs to this thread.
    source = select(Artifact.id).where(
        Artifact.workspace_id == HandoffCase.workspace_id,
        Artifact.id == HandoffCase.source_artifact_id,
        Artifact.thread_id == HandoffCase.thread_id,
    )
    return select(HandoffCase).where(thread_scope(HandoffCase.thread_id), source.exists())


def _read_query(permissions):
    query = _case_query()
    if HANDOFF_HANDLE not in permissions:
        query = query.options(load_only(*_METADATA, raiseload=True))
    return query


def _project(row, permissions):
    if row is None or HANDOFF_HANDLE in permissions:
        return row
    # A cached ORM identity can already contain the full case. Never return
    # it to a metadata reader or mutate the retained evidence in place.
    return HandoffCase(
        **{attr.key: getattr(row, attr.key) for attr in _METADATA},
        closure_reason=None,
        unresolved_items=[],
    )


def fail(code, message, status=409):
    raise AgentHubError(code, message, status)


async def access(session, context, permission, *, user_id=None):
    """Lock relevant membership rows so revocation cannot race a committed write."""
    workspace_id = UUID(context.workspace_id)
    if context.user_id is None:
        fail("FORBIDDEN", "Current membership is required.", 403)
    actor_id = user_id or UUID(context.user_id)
    workspace = await session.get(Workspace, workspace_id)
    if workspace is None or workspace.organization_id != UUID(context.organization.organization_id):
        fail("FORBIDDEN", "Current membership is required.", 403)
    active = await session.scalar(
        select(User.is_active).where(User.id == actor_id).with_for_update(read=True)
    )
    if not active:
        fail("FORBIDDEN", "Current membership is required.", 403)
    org_role = await session.scalar(
        select(OrganizationMembership.role)
        .where(
            OrganizationMembership.organization_id == workspace.organization_id,
            OrganizationMembership.user_id == actor_id,
        )
        .with_for_update(read=True)
    )
    member_role = await session.scalar(
        select(WorkspaceMembership.role)
        .where(
            WorkspaceMembership.workspace_id == workspace_id,
            WorkspaceMembership.organization_id == workspace.organization_id,
            WorkspaceMembership.user_id == actor_id,
        )
        .with_for_update(read=True)
    )
    permissions = resolve_permissions(org_role, member_role) if org_role else frozenset()
    if user_id is None:
        permissions = permissions.intersection(context.permissions)
    if permission not in permissions:
        fail("FORBIDDEN", "Current membership does not permit this action.", 403)
    return workspace, actor_id, permissions


def source_hash(artifact):
    return canonical_json_hash(
        {
            "type": artifact.type,
            "title": artifact.title,
            "content": artifact.content,
            "thread_id": str(artifact.thread_id),
            "run_id": str(artifact.run_id) if artifact.run_id else None,
        }
    )


class HandoffService:
    def __init__(self, session_factory):
        self.session_factory = session_factory

    async def open(self, context, artifact_id):
        async with self.session_factory() as session:
            workspace, actor, _ = await access(session, context, HANDOFF_HANDLE)
            # Thread deletion locks the thread too; then both sides lock the source.
            thread_id = await session.scalar(
                select(Artifact.thread_id).where(
                    Artifact.workspace_id == workspace.id, Artifact.id == artifact_id
                )
            )
            if thread_id is None:
                fail("ARTIFACT_NOT_FOUND", "The artifact was not found.", 404)
            locked = await session.scalar(
                select(AgentThread.id)
                .where(
                    thread_scope(AgentThread.id),
                    AgentThread.workspace_id == workspace.id,
                    AgentThread.id == thread_id,
                )
                .with_for_update()
            )
            if locked is None:
                fail("ARTIFACT_NOT_FOUND", "The artifact was not found.", 404)
            source = await session.scalar(
                select(Artifact)
                .where(
                    Artifact.workspace_id == workspace.id,
                    Artifact.id == artifact_id,
                    Artifact.thread_id == thread_id,
                    thread_scope(Artifact.thread_id),
                )
                .with_for_update()
                .execution_options(populate_existing=True)
            )
            if source is None:
                fail("ARTIFACT_NOT_FOUND", "The artifact was not found.", 404)
            if source.type != SUPPORT_HANDOFF:
                fail("HANDOFF_SOURCE_INVALID", "A support handoff artifact is required.", 422)
            existing = await session.scalar(
                select(HandoffCase).where(
                    HandoffCase.source_artifact_id == source.id,
                    HandoffCase.workspace_id == workspace.id,
                )
            )
            if existing is not None:
                if existing.thread_id != thread_id:
                    fail("ARTIFACT_NOT_FOUND", "The artifact was not found.", 404)
                return existing
            if source.run_id is not None:
                eligible = await session.scalar(
                    select(AgentRun.id)
                    .where(
                        AgentRun.workspace_id == workspace.id,
                        AgentRun.thread_id == thread_id,
                        AgentRun.id == source.run_id,
                        eligible_run(),
                    )
                    .with_for_update(read=True)
                )
                if eligible is None:
                    fail("ARTIFACT_NOT_FOUND", "The artifact was not found.", 404)
            row = HandoffCase(
                workspace_id=workspace.id,
                thread_id=source.thread_id,
                source_artifact_id=source.id,
                source_hash=source_hash(source),
                created_by=actor,
            )
            session.add(row)
            await session.flush()
            self.audit(session, context, workspace, actor, row, "opened")
            await session.commit()
            await session.refresh(row)
            return row

    async def list_for_thread(self, context, thread_id, *, limit=50, offset=0):
        async with self.session_factory() as session:
            workspace, _, permissions = await access(session, context, WORKSPACE_READ)
            thread = await session.scalar(
                select(AgentThread.id).where(
                    thread_scope(AgentThread.id),
                    AgentThread.workspace_id == workspace.id,
                    AgentThread.id == thread_id,
                )
            )
            if thread is None:
                fail("THREAD_NOT_FOUND", "The thread was not found.", 404)
            rows = await session.scalars(
                _read_query(permissions)
                .where(HandoffCase.workspace_id == workspace.id, HandoffCase.thread_id == thread_id)
                .order_by(HandoffCase.created_at.desc(), HandoffCase.id.desc())
                .limit(max(1, min(limit, 200)))
                .offset(max(0, offset))
            )
            return [_project(row, permissions) for row in rows]

    async def get_for_artifact(self, context, artifact_id):
        async with self.session_factory() as session:
            workspace, _, permissions = await access(session, context, WORKSPACE_READ)
            exists = await session.scalar(
                select(Artifact.id).where(
                    Artifact.workspace_id == workspace.id,
                    Artifact.id == artifact_id,
                    thread_scope(Artifact.thread_id),
                )
            )
            if exists is None:
                fail("ARTIFACT_NOT_FOUND", "The artifact was not found.", 404)
            row = await session.scalar(
                _read_query(permissions).where(
                    HandoffCase.workspace_id == workspace.id,
                    HandoffCase.source_artifact_id == artifact_id,
                )
            )
            return _project(row, permissions)

    async def assignees(self, context):
        async with self.session_factory() as session:
            workspace, _, _ = await access(session, context, WORKSPACE_ADMIN)
            rows = await session.execute(
                select(User, OrganizationMembership.role, WorkspaceMembership.role)
                .join(OrganizationMembership, OrganizationMembership.user_id == User.id)
                .outerjoin(
                    WorkspaceMembership,
                    (WorkspaceMembership.user_id == User.id)
                    & (WorkspaceMembership.workspace_id == workspace.id),
                )
                .where(
                    OrganizationMembership.organization_id == workspace.organization_id,
                    User.is_active.is_(True),
                )
                .order_by(User.email, User.id)
            )
            return [
                {"user_id": user.id, "email": user.email}
                for user, org, member in rows
                if HANDOFF_HANDLE in resolve_permissions(org, member)
            ]

    async def assign(self, context, case_id, *, expected_version, assignee_id):
        return await self.change(
            context, case_id, expected_version, "assigned", assignee_id=assignee_id
        )

    async def claim(self, context, case_id, *, expected_version):
        return await self.change(context, case_id, expected_version, "claimed")

    async def close(self, context, case_id, *, expected_version, reason, unresolved_items):
        if not isinstance(reason, str) or not reason.strip() or len(reason) > 4000:
            fail("HANDOFF_INVALID", "A bounded closure reason is required.", 422)
        if (
            not isinstance(unresolved_items, list)
            or len(unresolved_items) > 50
            or any(
                not isinstance(v, str) or not v.strip() or len(v) > 1000 for v in unresolved_items
            )
        ):
            fail("HANDOFF_INVALID", "Unresolved items are invalid.", 422)
        return await self.change(
            context,
            case_id,
            expected_version,
            "closed",
            reason=reason.strip(),
            unresolved_items=[v.strip() for v in unresolved_items],
        )

    async def change(self, context, case_id, expected_version, action, **payload):
        if type(expected_version) is not int or expected_version < 1:
            fail("HANDOFF_INVALID", "A positive integer version is required.", 422)
        async with self.session_factory() as session:
            workspace, actor, _ = await access(
                session, context, WORKSPACE_ADMIN if action == "assigned" else HANDOFF_HANDLE
            )
            row = await session.scalar(
                _case_query()
                .where(HandoffCase.workspace_id == workspace.id, HandoffCase.id == case_id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
            if row is None:
                fail("HANDOFF_NOT_FOUND", "The handoff was not found.", 404)
            request_hash = (
                canonical_json_hash(
                    {"actor": str(actor), "expected_version": expected_version, **payload}
                )
                if action == "closed"
                else None
            )
            if (
                action == "closed"
                and row.status == "CLOSED"
                and row.close_request_hash == request_hash
            ):
                return row
            if row.version != expected_version:
                fail("HANDOFF_VERSION_CONFLICT", "The handoff changed; refresh before retrying.")
            if row.status == "CLOSED":
                fail("HANDOFF_STATE_CONFLICT", "The handoff is already closed.")
            now = datetime.now(UTC)
            if action == "assigned":
                await access(session, context, HANDOFF_HANDLE, user_id=payload["assignee_id"])
                row.assignee_id = payload["assignee_id"]
                row.claimed_by = None
                row.claimed_at = None
                row.status = "ASSIGNED"
            elif action == "claimed":
                if row.status not in {"OPEN", "ASSIGNED"}:
                    fail("HANDOFF_STATE_CONFLICT", "The handoff is already being handled.")
                if row.status == "ASSIGNED" and row.assignee_id != actor:
                    fail("FORBIDDEN", "Only the assigned member can claim this handoff.", 403)
                row.assignee_id = row.claimed_by = actor
                row.claimed_at = now
                row.status = "IN_PROGRESS"
            else:
                if row.status == "ASSIGNED" and row.assignee_id != actor:
                    fail("FORBIDDEN", "This handoff is assigned to another member.", 403)
                if row.status != "IN_PROGRESS":
                    fail("HANDOFF_STATE_CONFLICT", "Claim the handoff before closing it.")
                if row.claimed_by != actor:
                    fail("FORBIDDEN", "Only the current handler can close this handoff.", 403)
                row.status = "CLOSED"
                row.closed_by = actor
                row.closed_at = now
                row.closure_reason = payload["reason"]
                row.unresolved_items = payload["unresolved_items"]
                row.close_request_hash = request_hash
            row.version += 1
            row.updated_at = now
            self.audit(session, context, workspace, actor, row, action)
            await session.commit()
            await session.refresh(row)
            return row

    @staticmethod
    def audit(session, context, workspace, actor, row, action):
        append_audit(
            session,
            action="handoff." + action,
            resource_type="handoff",
            resource_id=str(row.id),
            workspace_id=workspace.id,
            organization_id=workspace.organization_id,
            actor_user_id=actor,
            request_id=context.request_id,
            safe_metadata={
                "source_artifact_id": str(row.source_artifact_id),
                "source_hash": row.source_hash,
                "version": row.version,
                "status": row.status,
                "assignee_id": str(row.assignee_id) if row.assignee_id else None,
                "closure_hash": row.close_request_hash,
            },
        )
