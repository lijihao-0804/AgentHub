"""Beat consumer for durable, opt-in approval notifications."""

from apps.worker.celery_app import celery_app
from apps.worker.runtime import run_in_worker_runtime
from packages.approvals.notifications import ApprovalWebhook, deliver_notifications
from packages.core.config.settings import get_settings
from packages.evaluation.approval_adapter import ApprovalEvidence


@celery_app.task(name="agenthub.notify_pending_approvals", ignore_result=True)
def notify_pending_approvals() -> None:
    settings = get_settings()
    hook = ApprovalWebhook.from_settings(settings)
    if hook is not None:
        run_in_worker_runtime(
            lambda factory: deliver_notifications(
                factory, hook, approval_evidence=ApprovalEvidence()
            ),
            settings=settings,
        )
