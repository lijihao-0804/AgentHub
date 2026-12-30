from __future__ import annotations

from celery import Celery
from celery.signals import (
    heartbeat_sent,
    task_postrun,
    task_prerun,
    worker_process_init,
    worker_process_shutdown,
    worker_ready,
    worker_shutdown,
)

from apps.worker.health import ConsumerHealth
from apps.worker.runtime import init_worker_runtime, shutdown_worker_runtime
from apps.worker.tasks.retention_policy import retention_days
from apps.worker.tasks.vector_gc_policy import gc_policy
from packages.agent_runtime.adapters.langgraph import configure_windows_asyncio_policy
from packages.core.config.settings import Settings, get_settings
from packages.knowledge.composition import (
    close_production_retrieval_components,
    warm_retrieval_components,
)
from packages.observability.instrumentation import (
    init_worker_telemetry,
    shutdown_worker_telemetry,
    task_finished,
    task_started,
)


def create_celery_app(settings: Settings | None = None) -> Celery:
    configure_windows_asyncio_policy()
    app_settings = settings or get_settings()
    app = Celery(
        "agenthub",
        broker=app_settings.redis_url,
        include=[
            "apps.worker.tasks.agent_runs",
            "apps.worker.tasks.knowledge",
            "apps.worker.tasks.vector_gc",
            "apps.worker.tasks.approvals",
            "apps.worker.tasks.approval_notifications",
            "apps.worker.tasks.run_retention",
            "apps.worker.tasks.run_metrics_hourly",
            "apps.worker.tasks.evaluation",
            "apps.worker.tasks.evaluation_scoring",
            "apps.worker.tasks.evaluation_online",
            "apps.worker.tasks.judge_calibration",
            "apps.worker.tasks.memories",
            "apps.worker.tasks.memory_governance",
            "apps.worker.tasks.summary_leases",
            "apps.worker.tasks.wiki",
        ],
    )
    if app_settings.testing and app_settings.test_queue:
        app.conf.task_default_queue = app_settings.test_queue
    app.conf.broker_transport_options.update(
        visibility_timeout=app_settings.celery_visibility_timeout_seconds
    )
    if app.IS_WINDOWS:
        # Kombu Redis maps this to the BRPOP timeout. Let Celery's synchronous
        # drain (2 s) time out first so an idle poll reaches restore_visible.
        # Linux uses the event loop's scheduled restore. Keep visibility intact.
        app.conf.broker_transport_options.update(polling_interval=4)
    app.conf.update(
        task_ignore_result=True,
        task_acks_late=True,
        task_reject_on_worker_lost=True,
        worker_prefetch_multiplier=1,
        task_track_started=False,
        enable_utc=True,
        timezone="UTC",
        beat_schedule={
            **{
                f"memory-governance-{workspace}": {
                    "task": "agenthub.govern_workspace_memories",
                    "schedule": 900.0,
                    "args": (str(workspace),),
                    "options": {"expires": 900},
                }
                for workspace in app_settings.memory_governance_workspaces
            },
            **{
                f"run-metrics-hourly-{workspace}": {
                    "task": "agenthub.refresh_run_metrics_hourly",
                    "schedule": 60.0,
                    "args": (str(workspace),),
                    "options": {"expires": 60},
                }
                for workspace in app_settings.run_metrics_hourly_workspaces
            },
            "monitor-judge-drift": {
                "task": "agenthub.monitor_judge_drift",
                "schedule": 3600.0,
            },
            **{
                f"preview-vector-gc-{workspace}": {
                    "task": "agenthub.gc_knowledge_vectors",
                    "schedule": 86400.0,
                    "args": (str(workspace),),
                    "options": {"expires": 3600},
                }
                for workspace in gc_policy()
            },
            "notify-pending-approvals": {
                "task": "agenthub.notify_pending_approvals",
                "schedule": 30.0,
            },
            **{
                f"archive-run-history-{workspace}": {
                    "task": "agenthub.archive_run_history",
                    "schedule": 3600.0,
                    "args": (str(workspace),),
                    "options": {"expires": 3600},
                }
                for workspace in retention_days()
            },
            "reconcile-wiki": {"task": "agenthub.reconcile_wiki", "schedule": 60.0},
            "recover-summary-leases": {
                "task": "agenthub.recover_summary_leases",
                "schedule": 60.0,
            },
            "reconcile-memories": {"task": "agenthub.reconcile_memories", "schedule": 60.0},
            "reconcile-knowledge-ingestion": {
                "task": "agenthub.reconcile_knowledge_ingestion",
                "schedule": 60.0,
            },
            "reconcile-approval-runs": {
                "task": "agenthub.reconcile_approval_runs",
                "schedule": float(app_settings.approval_reconciliation_interval_seconds),
            },
            "reconcile-online-samples": {
                "task": "agenthub.reconcile_online_samples",
                "schedule": 60.0,
                "options": {"expires": 60},
            },
            "reconcile-scoring-runs": {
                "task": "agenthub.reconcile_scoring_runs",
                "schedule": 60.0,
            },
            "reconcile-evaluation-runs": {
                "task": "agenthub.reconcile_evaluation_runs",
                "schedule": 60.0,
            },
        },
    )
    for entry in app.conf.beat_schedule.values():
        # A late tick must not duplicate the next sweep after a broker backlog.
        entry.setdefault("options", {}).setdefault("expires", max(1, int(entry["schedule"])))
    return app


celery_app = create_celery_app()
_health = ConsumerHealth()
worker_ready.connect(_health.ready, dispatch_uid="agenthub.health.ready")
heartbeat_sent.connect(_health.heartbeat, dispatch_uid="agenthub.health.heartbeat")
worker_shutdown.connect(_health.close, dispatch_uid="agenthub.health.close")
task_prerun.connect(task_started, dispatch_uid="agenthub.telemetry.start")
task_postrun.connect(task_finished, dispatch_uid="agenthub.telemetry.end")


@worker_process_init.connect
def _warm_worker_retrieval_components(**_kwargs) -> None:
    """Pay for the models once per child process, before any task is claimed.

    The components cache is process-local and Celery forks its children after
    the app is imported, so a warm in the parent would not be inherited on
    every platform. Ingestion can afford a cold load inside its lease; an agent
    run executing `search_knowledge` here cannot -- the tool gives up at 30s.
    """

    settings = get_settings()
    init_worker_telemetry(settings)
    if not settings.testing:
        init_worker_runtime(settings)
    if not settings.knowledge_warm_models_on_start or settings.testing:
        return
    warm_retrieval_components(settings)


@worker_process_shutdown.connect
def _close_worker_retrieval_components(**_kwargs) -> None:
    shutdown_worker_telemetry()
    close_production_retrieval_components()
    shutdown_worker_runtime()


__all__ = ["celery_app", "create_celery_app"]
