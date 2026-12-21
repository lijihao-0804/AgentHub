"""Move closed Run history into same-database storage, atomically per batch."""

from datetime import UTC, datetime, timedelta
from uuid import UUID

from sqlalchemy import text

from apps.worker.celery_app import celery_app
from apps.worker.runtime import run_in_worker_runtime
from apps.worker.tasks.retention_policy import retention_days
from packages.agent_runtime.adapters.langgraph.checkpoint import checkpoint_thread_id

# Every reference is workspace-qualified. A missing parent or unknown state
# also protects history. Interactive cleanup can outlive the experiment.
_ELIGIBLE = """
r.workspace_id = :workspace
AND r.status IN ('SUCCEEDED','FAILED','CANCELLED') AND r.completed_at < :cutoff
AND r.execution_owner IS NULL AND r.execution_lease_expires_at IS NULL
AND NOT r.resume_pending AND r.waiting_approval_id IS NULL
AND NOT EXISTS (
    SELECT FROM evaluation_online_samples s
    WHERE s.workspace_id=r.workspace_id AND s.source_run_id=r.id
      AND s.included AND s.state <> 'SCORED'
)
AND NOT EXISTS (
    SELECT FROM approvals a WHERE a.workspace_id=r.workspace_id AND a.run_id=r.id
    AND (a.decision_status='PENDING' OR a.execution_status IN ('CLAIMED','UNKNOWN_OUTCOME')
         OR (a.decision_status='APPROVED' AND a.execution_status='NOT_STARTED'))
)
AND NOT EXISTS (
    SELECT FROM (
        SELECT c.experiment_run_id, c.status AS case_status,
               e.execution_status, e.cleanup_status
        FROM evaluation_experiment_case_results c
        LEFT JOIN evaluation_interactive_episodes e
          ON e.workspace_id=c.workspace_id AND e.case_id=c.id
        WHERE c.workspace_id=r.workspace_id AND (
            c.agent_run_id=r.id OR c.id IN (
                SELECT case_id FROM evaluation_interactive_episode_turns
                WHERE workspace_id=r.workspace_id AND agent_run_id=r.id
                UNION ALL
                SELECT case_id FROM run_budget_accounts
                WHERE workspace_id=r.workspace_id AND run_id=r.id
            )
        )
        UNION ALL
        SELECT experiment_run_id, NULL, NULL, NULL FROM evaluation_run_bindings
        WHERE workspace_id=r.workspace_id AND agent_run_id=r.id
        UNION ALL
        SELECT experiment_run_id, NULL, NULL, NULL FROM evaluation_evidence_records
        WHERE workspace_id=r.workspace_id AND agent_run_id=r.id
        UNION ALL
        SELECT evaluation_run_id, NULL, NULL, NULL FROM case_budget_run_bindings
        WHERE workspace_id=r.workspace_id AND agent_run_id=r.id
    ) ref
    LEFT JOIN evaluation_experiment_runs x
      ON x.workspace_id=r.workspace_id AND x.id=ref.experiment_run_id
    WHERE x.id IS NULL OR x.status NOT IN ('SUCCEEDED','FAILED','CANCELLED')
       OR ref.case_status NOT IN ('SUCCEEDED','FAILED','CANCELLED')
       OR ref.execution_status NOT IN ('COMPLETED','TERMINATED')
       OR ref.cleanup_status <> 'TEARDOWN_COMPLETE'
)
"""

# Only these static identifiers are interpolated. Keep BYTEA in PostgreSQL's
# lossless hex representation; never deserialize checkpoint contents in Python.
_SOURCES = {
    "checkpoint_writes": "langgraph_checkpoint.checkpoint_writes",
    "checkpoint_blobs": "langgraph_checkpoint.checkpoint_blobs",
    "checkpoints": "langgraph_checkpoint.checkpoints",
    "agent_run_events": "agent_run_events",
}


def _source_filter(source: str, *, candidate: bool) -> str:
    if source == "agent_run_events":
        return (
            "workspace_id=r.workspace_id AND agent_run_id=r.id"
            if candidate
            else "workspace_id=:workspace AND agent_run_id=:run"
        )
    if candidate:
        return "thread_id = 'agenthub:' || r.workspace_id::text || ':' || r.id::text"
    return "thread_id=:thread"


_HAS_HISTORY = " OR ".join(
    f"EXISTS (SELECT FROM {table} WHERE {_source_filter(source, candidate=True)})"
    for source, table in _SOURCES.items()
)
_CANDIDATES = text(f"""
    SELECT r.id FROM agent_runs r WHERE {_ELIGIBLE} AND ({_HAS_HISTORY})
    ORDER BY r.completed_at, r.id LIMIT :batch FOR UPDATE OF r SKIP LOCKED
""")
_RECHECK = text(f"SELECT r.id FROM agent_runs r WHERE r.id=:run AND {_ELIGIBLE}")
_MOVES = {
    source: text(f"""
        WITH moved AS (
            DELETE FROM {table} AS h WHERE {_source_filter(source, candidate=False)}
            RETURNING to_jsonb(h) AS payload
        ), archived AS (
            INSERT INTO agent_run_retention_archives (workspace_id,run_id,source_table,payload)
            SELECT :workspace, :run, :source, payload FROM moved RETURNING id
        )
        SELECT (SELECT count(*) FROM moved), (SELECT count(*) FROM archived)
    """)
    for source, table in _SOURCES.items()
}


async def archive_batch(factory, workspace_id: UUID, days: int, *, batch_size: int = 25) -> int:
    if type(days) is not int or not 1 <= days <= 36500 or not 1 <= batch_size <= 100:
        raise ValueError("Invalid Run retention bounds")
    params = {
        "workspace": workspace_id,
        "cutoff": datetime.now(UTC) - timedelta(days=days),
        "batch": batch_size,
    }
    count = 0
    async with factory.begin() as session:
        await session.execute(text("SET LOCAL bytea_output = 'hex'"))
        runs = list(await session.scalars(_CANDIDATES, params))
        for run_id in runs:
            keys = dict(params, run=run_id, thread=checkpoint_thread_id(workspace_id, run_id))
            # Fresh READ COMMITTED snapshot after acquiring the Run FK fence.
            if await session.scalar(_RECHECK, keys) is None:
                continue
            for source, statement in _MOVES.items():
                moved, archived = (
                    await session.execute(statement, dict(keys, source=source))
                ).one()
                if moved != archived:
                    raise RuntimeError("Incomplete Run history archive")
                if source == "agent_run_events" and moved:
                    await session.execute(
                        text(
                            "UPDATE agent_runs SET event_log_complete=false "
                            "WHERE workspace_id=:workspace AND id=:run"
                        ),
                        keys,
                    )
                count += archived
    return count


@celery_app.task(name="agenthub.archive_run_history", ignore_result=True)
def archive_run_history(workspace_id: str) -> None:
    # No TTL or wildcard is accepted from a broker message. Recheck opt-in
    # even for delayed deliveries after policy removal.
    workspace = UUID(workspace_id)
    days = retention_days().get(workspace)
    if days is not None:
        run_in_worker_runtime(lambda factory: archive_batch(factory, workspace, days))
