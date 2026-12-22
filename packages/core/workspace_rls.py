"""Transaction-local PostgreSQL workspace binding for opt-in session factories.

This protects against omitted filters, not arbitrary SQL: custom GUCs are
writable by the database client. Never accept a workspace from transport
metadata here. The caller must have verified access or loaded a trusted job
and reconstructed its execution context. Keep sessions inside that scope.
"""

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from uuid import UUID

from sqlalchemy import Connection, event, text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession
from sqlalchemy.orm import ORMExecuteState, Session, SessionTransaction

from packages.core.execution_context.models import WorkspaceExecutionContext

_workspace: ContextVar[UUID | None] = ContextVar("verified_workspace", default=None)
_SET_LOCAL = text("SELECT set_config('app.workspace_id', :workspace_id, true)")


class WorkspaceSession(Session):
    """Only for agenthub_workspace. Control and maintenance use separate pools."""

    workspace_id: UUID | None = None


def _pin(session: WorkspaceSession, workspace_id: UUID | None) -> None:
    if session.workspace_id is not None and session.workspace_id != workspace_id:
        raise RuntimeError("Cannot reuse a workspace session outside its original scope")
    session.workspace_id = workspace_id


def _check_scope(session: Session) -> None:
    # after_begin does not fire again for an already-open transaction.
    if isinstance(session, WorkspaceSession) and session.workspace_id is not None:
        _pin(session, _workspace.get())


@event.listens_for(WorkspaceSession, "do_orm_execute")
def _check_statement(state: ORMExecuteState) -> None:
    _check_scope(state.session)


@event.listens_for(WorkspaceSession, "before_flush")
def _check_flush(session, flush_context, instances) -> None:
    _check_scope(session)


@event.listens_for(WorkspaceSession, "after_begin")
def _begin(session: WorkspaceSession, transaction: SessionTransaction, connection: Connection):
    if transaction.nested:
        return
    workspace_id = _workspace.get()
    _pin(session, workspace_id)
    # Reject accidental use of the privileged DSN even during unscoped auth.
    if not connection.scalar(
        text("""
        SELECT current_user = 'agenthub_workspace' AND session_user = current_user
            AND NOT rolsuper AND NOT rolbypassrls AND NOT rolcreaterole
            AND NOT EXISTS (
                SELECT FROM pg_roles elevated
                WHERE elevated.rolname IN ('agenthub_control', 'agenthub_worker')
                AND pg_has_role(current_user, elevated.oid, 'MEMBER')
            )
        FROM pg_roles WHERE rolname = current_user
    """)
    ):
        raise RuntimeError("Workspace sessions require an unprivileged agenthub_workspace role")
    connection.execute(_SET_LOCAL, {"workspace_id": str(workspace_id or "")})


@contextmanager
def workspace_scope(context: WorkspaceExecutionContext) -> Iterator[None]:
    """Wrap one verified API request or worker job, including its child sessions."""
    if not isinstance(context, WorkspaceExecutionContext):
        raise TypeError("Expected a verified WorkspaceExecutionContext")
    with verified_workspace_scope(UUID(context.workspace_id)):
        yield


@contextmanager
def verified_workspace_scope(workspace_id: UUID) -> Iterator[None]:
    """Internal boundary for persisted job ownership or verified API access only."""
    if not isinstance(workspace_id, UUID):
        raise TypeError("Expected verified workspace UUID")
    if _workspace.get() not in (None, workspace_id):
        raise RuntimeError("Cannot switch workspace within a verified scope")
    token = _workspace.set(workspace_id)
    try:
        yield
    finally:
        _workspace.reset(token)


async def bind_workspace_session(session: AsyncSession) -> None:
    """Bind an already-open authentication transaction inside workspace_scope."""
    workspace_id = _workspace.get()
    sync = session.sync_session
    if workspace_id is None or not isinstance(sync, WorkspaceSession):
        raise RuntimeError("Verified workspace and workspace session factory required")
    if session.in_nested_transaction():
        raise RuntimeError("Bind workspace before opening savepoints")
    _pin(sync, workspace_id)
    if session.in_transaction():
        await session.execute(_SET_LOCAL, {"workspace_id": str(workspace_id)})


# Current guard coverage. Keep historical Alembic table lists frozen.
PROTECTED_TABLES = (
    "agent_runs",
    "approvals",
    "documents",
    "workspace_memories",
    "evaluation_ablation_results",
    "evaluation_dataset_items",
    "evaluation_dataset_versions",
    "evaluation_datasets",
    "evaluation_dispatch_decisions",
    "evaluation_dispatch_permits",
    "evaluation_environment_profiles",
    "evaluation_evidence_assessments",
    "evaluation_evidence_records",
    "evaluation_execution_policies",
    "evaluation_execution_policy_revocations",
    "evaluation_execution_policy_versions",
    "evaluation_experiment_case_results",
    "evaluation_experiment_comparisons",
    "evaluation_experiment_holdout_exposures",
    "evaluation_experiment_runs",
    "evaluation_experiment_variants",
    "evaluation_experiments",
    "evaluation_holdout_answer_grants",
    "evaluation_holdout_budgets",
    "evaluation_interactive_episode_turns",
    "evaluation_interactive_episodes",
    "evaluation_judge_calibration_runs",
    "evaluation_metric_results",
    "evaluation_metric_snapshots",
    "evaluation_online_policies",
    "evaluation_online_samples",
    "evaluation_profile_versions",
    "evaluation_profiles",
    "evaluation_release_gate_decisions",
    "evaluation_release_gate_policies",
    "evaluation_rubric_versions",
    "evaluation_run_bindings",
    "evaluation_scoring_runs",
    "coach_bindings",
    "coach_requests",
    "voice_turns",
)


def set_enforcement(connection: Connection, *, enabled: bool) -> None:
    """Switch current guards in an owner transaction with a trusted search path (0102+)."""
    actions = ("ENABLE", "FORCE") if enabled else ("NO FORCE", "DISABLE")
    for table in PROTECTED_TABLES:
        for action in actions:
            connection.execute(text(f"ALTER TABLE {table} {action} ROW LEVEL SECURITY"))


# Frozen 0091 as deparsed by PostgreSQL. Fail closed on drift, including
# a restrictive policy whose USING or WITH CHECK was replaced by TRUE.
_WORKSPACE_GUARD = (
    "((CURRENT_USER = ANY (ARRAY['agenthub_control'::name, 'agenthub_worker'::name])) "
    "OR ((CURRENT_USER = 'agenthub_workspace'::name) AND (workspace_id = "
    "(NULLIF(current_setting('app.workspace_id'::text, true), ''::text))::uuid)))"
)


def enforce_database_role(engine: AsyncEngine, role: str) -> None:
    """Check the actual login and deployed guard on every production transaction."""
    if role not in {"agenthub_workspace", "agenthub_control", "agenthub_worker"}:
        raise ValueError("Unknown database role")

    @event.listens_for(engine.sync_engine, "begin")
    def verify(connection: Connection) -> None:
        valid = connection.scalar(
            text("""
                SELECT current_user = :role AND session_user = current_user
                    AND NOT rolsuper AND NOT rolbypassrls AND NOT rolcreaterole
                    AND NOT EXISTS (
                        SELECT FROM pg_roles r
                        WHERE r.rolname IN (
                            'agenthub_control', 'agenthub_worker', 'agenthub_workspace'
                        )
                          AND r.rolname <> current_user
                          AND pg_has_role(current_user, r.oid, 'MEMBER')
                    )
                    AND (
                        SELECT count(*) FROM pg_class c
                        JOIN pg_policy p ON p.polrelid = c.oid
                        WHERE c.relname = ANY(CAST(:tables AS text[]))
                          AND pg_table_is_visible(c.oid)
                          AND c.relrowsecurity AND c.relforcerowsecurity
                          AND c.relowner <> pg_roles.oid
                          AND p.polname = 'ah_workspace' AND NOT p.polpermissive
                          AND p.polroles = ARRAY[0::oid]
                          AND p.polcmd = '*'
                          AND pg_get_expr(p.polqual, c.oid) = :guard
                          AND pg_get_expr(p.polwithcheck, c.oid) = :guard
                    ) = :expected
                FROM pg_roles WHERE rolname = current_user
            """),
            {
                "role": role,
                "tables": list(PROTECTED_TABLES),
                "expected": len(PROTECTED_TABLES),
                "guard": _WORKSPACE_GUARD,
            },
        )
        if not valid:
            raise RuntimeError("Database role or deployed workspace RLS policies invalid")
