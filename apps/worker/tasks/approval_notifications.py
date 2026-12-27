"""Beat consumer for durable, opt-in approval notifications."""

from uuid import UUID

from apps.worker.celery_app import celery_app
from apps.worker.runtime import run_in_worker_runtime
from packages.approvals.notifications import ApprovalWebhook, deliver_notifications
from packages.core.config.settings import get_settings
from packages.evaluation.approval_adapter import ApprovalEvidence


@celery_app.task(name="agenthub.notify_pending_approvals", ignore_result=True)
def notify_pending_approvals() -> None:
    settings = get_settings()
    hook = ApprovalWebhook.from_settings(settings)
    if isinstance(hook, tuple):
        for item in hook:
            notify_workspace_approvals.apply_async(args=(str(item.workspace_id),), expires=30)
    elif hook is not None:
        _deliver(hook, settings)


@celery_app.task(name="agenthub.notify_workspace_approvals", ignore_result=True)
def notify_workspace_approvals(workspace_id: str) -> None:
    settings = get_settings()
    hooks = ApprovalWebhook.from_settings(settings)
    if hooks is None:
        return
    workspace = UUID(workspace_id)
    for hook in hooks if isinstance(hooks, tuple) else (hooks,):
        if hook.workspace_id == workspace:
            _deliver(hook, settings)
            return


def _deliver(hook: ApprovalWebhook, settings) -> None:
    run_in_worker_runtime(
        lambda factory: deliver_notifications(factory, hook, approval_evidence=ApprovalEvidence()),
        settings=settings,
    )
