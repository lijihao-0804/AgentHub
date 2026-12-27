"""Worker role selection. Only persisted ownership can establish tenant scope."""

from collections.abc import Awaitable, Callable
from inspect import signature
from uuid import UUID

from celery import current_task
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from packages.core.config.settings import Settings
from packages.core.database import create_database
from packages.core.workspace_rls import (
    WorkspaceSession,
    enforce_database_role,
    verified_workspace_scope,
)

Factory = async_sessionmaker[AsyncSession]
# These reconcilers scan across workspaces and take no broker arguments.
_MAINTENANCE = frozenset(
    {
        "agenthub.reconcile_approval_runs",
        "agenthub.reconcile_evaluation_runs",
        "agenthub.reconcile_knowledge_ingestion",
        "agenthub.reconcile_memories",
        "agenthub.recover_summary_leases",
        "agenthub.reconcile_scoring_runs",
        "agenthub.reconcile_online_samples",
        "agenthub.reconcile_wiki",
    }
)
_JOBS = {
    "agenthub.execute_agent_run": ("agent_runs", "run_id"),
    "agenthub.extract_run_memories": ("agent_runs", "run_id"),
    "agenthub.observe_terminal_run": ("agent_runs", "run_id"),
    "agenthub.execute_experiment_run": ("evaluation_experiment_runs", "run_id"),
    "agenthub.execute_scoring_run": ("evaluation_scoring_runs", "scoring_run_id"),
    "agenthub.process_knowledge_ingestion": ("ingestion_jobs", "job_id"),
    "agenthub.compile_wiki": ("wiki_compilations", "job_id"),
}


async def _owner(control: Factory, name: str, args: dict) -> UUID:
    params = {}
    if name in _JOBS:
        table, key = _JOBS[name]
        query = f"SELECT workspace_id FROM {table} WHERE id = :id"
        params["id"] = UUID(str(args[key]))
    elif name in {"agenthub.notify_pending_approvals", "agenthub.notify_workspace_approvals"}:
        from packages.approvals.notifications import ApprovalWebhook
        from packages.core.config.settings import get_settings

        hook = ApprovalWebhook.from_settings(get_settings())
        if hook is None:
            raise RuntimeError("Workspace notifications disabled")
        query = "SELECT id FROM workspaces WHERE id = :id"
        if name == "agenthub.notify_pending_approvals":
            if args or isinstance(hook, tuple):
                raise RuntimeError("Explicit notification workspace required")
            params["id"] = hook.workspace_id
        else:
            workspace = UUID(str(args["workspace_id"]))
            bindings = hook if isinstance(hook, tuple) else (hook,)
            if not any(item.workspace_id == workspace for item in bindings):
                raise RuntimeError("Workspace notifications disabled")
            params["id"] = workspace
    elif name == "agenthub.govern_workspace_memories":
        from packages.core.config.settings import get_settings

        workspace = UUID(str(args["workspace_id"]))
        if workspace not in get_settings().memory_governance_workspaces:
            raise RuntimeError("Workspace memory governance disabled")
        query = "SELECT id FROM workspaces WHERE id = :id"
        params["id"] = workspace
    elif name == "agenthub.refresh_run_metrics_hourly":
        from packages.core.config.settings import get_settings

        workspace = UUID(str(args["workspace_id"]))
        if workspace not in get_settings().run_metrics_hourly_workspaces:
            raise RuntimeError("Workspace metrics disabled")
        query = "SELECT id FROM workspaces WHERE id = :id"
        params["id"] = workspace
    elif name == "agenthub.resume_agent_run":
        query = "SELECT workspace_id FROM approvals WHERE id = :id AND run_id = :run"
        params = {"id": UUID(str(args["approval_id"])), "run": UUID(str(args["run_id"]))}
    elif name in {"agenthub.archive_run_history", "agenthub.gc_knowledge_vectors"}:
        from apps.worker.tasks.retention_policy import retention_days
        from apps.worker.tasks.vector_gc_policy import gc_policy

        workspace = UUID(str(args["workspace_id"]))
        policy = retention_days() if name == "agenthub.archive_run_history" else gc_policy()
        if workspace not in policy:
            raise RuntimeError("Workspace maintenance disabled")
        query = "SELECT id FROM workspaces WHERE id = :id"
        params["id"] = workspace
    else:
        raise RuntimeError("Unclassified worker task")
    async with control() as session:
        owner = (await session.execute(text(query), params)).scalar_one_or_none()
    if owner is None or ("workspace_id" in args and UUID(str(args["workspace_id"])) != owner):
        raise RuntimeError("Unverified worker job ownership")
    return owner


async def _drift_workspaces(control: Factory, requested: set[UUID]) -> frozenset[UUID]:
    if not requested:
        raise RuntimeError("Workspace drift checks disabled")
    async with control() as session:
        persisted = await session.scalars(
            text("SELECT id FROM workspaces WHERE id = ANY(CAST(:ids AS uuid[]))"),
            {"ids": list(requested)},
        )
        if set(persisted) != requested:
            raise RuntimeError("Unverified worker job ownership")
    return frozenset(requested)


class WorkerRoles:
    """Dedicated lookup and maintenance pools. Never pass lookup to task code."""

    def __init__(self, settings: Settings):
        control = settings.rls_control_database_url
        worker = settings.rls_worker_database_url
        if settings.process_role != "worker" or control is None or worker is None:
            raise RuntimeError("Explicit worker process and RLS role URLs required")
        self.engines: list[AsyncEngine] = []

        def pool(url: str, role: str) -> Factory:
            engine, factory = create_database(
                url,
                pool_size=settings.db_pool_size,
                max_overflow=settings.db_max_overflow,
                pool_timeout=settings.db_pool_timeout,
                pool_recycle=settings.db_pool_recycle,
                command_timeout=settings.db_command_timeout,
            )
            enforce_database_role(engine, role)
            self.engines.append(engine)
            return factory

        self.control = pool(control.get_secret_value(), "agenthub_control")
        self.maintenance = pool(worker.get_secret_value(), "agenthub_worker")

    async def verify(self, tenant: Factory) -> None:
        if tenant.kw.get("sync_session_class") is not WorkspaceSession:
            raise RuntimeError("Worker requires the scoped session factory")
        for factory in (tenant, self.control, self.maintenance):
            async with factory() as session:
                await session.execute(text("SELECT 1"))

    async def close(self) -> None:
        for engine in self.engines:
            await engine.dispose()

    async def run[T](self, operation: Callable[[Factory], Awaitable[T]], tenant: Factory) -> T:
        # Read the executing Celery task and its actual bound arguments, never headers.
        task = current_task._get_current_object()
        if task is None:
            raise RuntimeError("Worker execution requires a registered Celery task")
        args = signature(task.run).bind(*task.request.args, **task.request.kwargs).arguments
        if task.name in _MAINTENANCE or task.name == "agenthub.monitor_judge_drift":
            if args:
                raise RuntimeError("Unexpected arguments for cross-workspace task")
            if task.name == "agenthub.reconcile_online_samples":
                from apps.worker.tasks.evaluation_online import sweep

                if operation is not sweep:
                    raise RuntimeError("Expected server-side online reconciliation")
                return await sweep(tenant, discovery=self.maintenance)
            if task.name in _MAINTENANCE:
                return await operation(self.maintenance)
            from apps.worker.tasks.judge_calibration import DriftBatch

            if type(operation) is not DriftBatch:
                raise RuntimeError("Expected a server-configured drift batch")
            verified = await _drift_workspaces(
                self.control, {binding.workspace_id for binding in operation.authorized}
            )
            return await operation(tenant, verified_workspaces=verified)
        if task.name == "agenthub.gc_knowledge_vectors":
            from apps.worker.tasks.vector_gc import VectorPreview, gc_knowledge_vectors

            # Never give a caller-supplied callback the cross-workspace pool.
            # Bind the fixed preview to this registered task's actual delivery.
            if (
                task is not gc_knowledge_vectors.app.tasks[task.name]
                or type(operation) is not VectorPreview
                or args.get("approval") is not None
                or not operation.matches(args["workspace_id"], args.get("offset"))
            ):
                raise RuntimeError("Expected the configured vector preview")
            workspace = await _owner(self.control, task.name, dict(args))
            with verified_workspace_scope(workspace):
                return await operation.verified(self.maintenance, workspace)
        workspace = await _owner(self.control, task.name, dict(args))
        with verified_workspace_scope(workspace):
            return await operation(tenant)
