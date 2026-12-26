"""ID-only Celery entry points for evaluation observation and historical scoring."""

from uuid import UUID

from sqlalchemy.exc import OperationalError

from apps.worker.celery_app import celery_app
from apps.worker.runtime import run_in_worker_runtime
from packages.control_plane.panel_access import lock_panel_manager
from packages.evaluation.online.terminal import ONLINE_TASK, observe
from packages.evaluation.scoring import dispatch
from packages.evaluation.scoring.dispatch import RESCORE_TASK, reconcile

_OPTIONS = dict(
    ignore_result=True,
    acks_late=True,
    reject_on_worker_lost=True,
    autoretry_for=(OperationalError, TimeoutError),
    retry_backoff=True,
    max_retries=3,
)


def _run(operation, workspace_id: str, run_id: str) -> None:
    try:
        workspace, run = UUID(workspace_id), UUID(run_id)
    except (ValueError, TypeError, AttributeError):
        return

    async def work(factory):
        async with factory() as session:
            await operation(session, workspace, run)

    run_in_worker_runtime(work)


async def execute(session, workspace_id: UUID, run_id: UUID) -> None:
    await dispatch.execute(session, workspace_id, run_id, authorize=lock_panel_manager)


@celery_app.task(name=RESCORE_TASK, **_OPTIONS)
def execute_scoring_run(workspace_id: str, scoring_run_id: str) -> None:
    _run(execute, workspace_id, scoring_run_id)


@celery_app.task(name=ONLINE_TASK, **_OPTIONS)
def observe_terminal_run(workspace_id: str, run_id: str) -> None:
    _run(observe, workspace_id, run_id)


@celery_app.task(name="agenthub.reconcile_scoring_runs", **_OPTIONS)
def reconcile_scoring_runs() -> None:
    async def work(factory):
        async with factory() as session:
            await reconcile(session, celery_app)

    run_in_worker_runtime(work)
