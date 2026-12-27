"""Recover expired summary ownership without dispatching provider requests."""

from datetime import UTC, datetime

from sqlalchemy import select

from apps.worker.celery_app import celery_app
from apps.worker.runtime import run_in_worker_runtime
from packages.agent_runtime.summary_models import ThreadSummaryJob
from packages.agent_runtime.summary_service import SummaryJobService
from packages.agent_runtime.summary_state import SummaryJobStatus

TASK = "agenthub.recover_summary_leases"
_BATCH = 64


async def sweep(factory) -> int:
    # Discovery is a hint only. Release the connection before recovering each
    # exact scope. The service rechecks time, state and owner under SKIP LOCKED.
    now = datetime.now(UTC)
    job = ThreadSummaryJob
    async with factory() as session:
        candidates = (
            await session.execute(
                select(job.workspace_id, job.thread_id)
                .where(
                    job.lease_token.is_not(None),
                    job.lease_expires_at <= now,
                    job.status.in_(
                        (
                            SummaryJobStatus.CLAIMED.value,
                            SummaryJobStatus.DISPATCH_INTENT.value,
                            SummaryJobStatus.RESPONSE_STORED.value,
                            SummaryJobStatus.VALIDATED.value,
                        )
                    ),
                )
                .order_by(job.lease_expires_at, job.id)
                .limit(_BATCH)
            )
        ).all()
    service = SummaryJobService(factory, max_recovery_batch=_BATCH)
    recovered = 0
    for workspace_id, thread_id in dict.fromkeys(candidates):
        rows = await service.recover_expired_leases(
            workspace_id=workspace_id, thread_id=thread_id, now=now, limit=_BATCH - recovered
        )
        recovered += len(rows)
        if recovered >= _BATCH:
            break
    return recovered


@celery_app.task(name=TASK, ignore_result=True)
def recover_summary_leases() -> None:
    run_in_worker_runtime(sweep)
