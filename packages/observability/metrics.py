"""Workspace-scoped PostgreSQL metrics for the M6 observability dashboard."""

from __future__ import annotations

from collections import defaultdict
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any
from uuid import UUID

from sqlalchemy import Select, and_, func, or_, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from packages.agent_runtime.coach_scope import ordinary_run
from packages.agent_runtime.models import AgentRun, AgentVersion
from packages.approvals.models import Approval
from packages.core.config.settings import get_settings
from packages.core.errors.exceptions import AgentHubError
from packages.core.execution_context.models import WorkspaceExecutionContext
from packages.observability.runs import _require_read, category_sql_prefixes, classify_failure

_FINISHED = ("SUCCEEDED", "FAILED", "CANCELLED", "NEEDS_ATTENTION")
_RUN_STATUSES = frozenset(
    {
        "RUNNING",
        "WAITING_APPROVAL",
        "SUCCEEDED",
        "FAILED",
        "NEEDS_ATTENTION",
        "CANCEL_REQUESTED",
        "CANCELLED",
    }
)
_MAX_WINDOW = timedelta(days=90)
_DEFAULT_WINDOW = timedelta(days=7)
_CURRENCIES = frozenset({"USD", "EUR", "CNY", "GBP", "JPY", "CAD", "AUD", "CHF"})


def _utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        raise AgentHubError(
            "INVALID_OBSERVABILITY_WINDOW", "Window timestamps must include UTC.", 422
        )
    return value.astimezone(UTC)


def normalize_window(
    start: datetime | None,
    end: datetime | None,
    *,
    now: datetime | None = None,
) -> tuple[datetime, datetime]:
    """Resolve a bounded UTC window without querying an unbounded history."""

    resolved_end = _utc(end) if end is not None else _utc(now or datetime.now(UTC))
    resolved_start = _utc(start) if start is not None else resolved_end - _DEFAULT_WINDOW
    if resolved_end <= resolved_start:
        raise AgentHubError(
            "INVALID_OBSERVABILITY_WINDOW", "The window must have a positive duration.", 422
        )
    if resolved_end - resolved_start > _MAX_WINDOW:
        raise AgentHubError(
            "INVALID_OBSERVABILITY_WINDOW", "The window cannot exceed 90 days.", 422
        )
    return resolved_start, resolved_end


def _duration_ms_expr() -> Any:
    return func.extract("epoch", AgentRun.completed_at - AgentRun.started_at) * 1000


def _decimal(value: Any) -> Decimal | None:
    if value is None:
        return None
    return Decimal(str(value))


def _float(value: Any) -> float | None:
    if value is None:
        return None
    return round(float(value), 3)


def _rate(numerator: int, denominator: int) -> dict[str, Any]:
    return {
        "numerator": numerator,
        "denominator": denominator,
        "rate": round(numerator / denominator, 6) if denominator else None,
    }


def _run_filters(
    workspace_id: UUID,
    start: datetime,
    end: datetime,
    agent_version_id: UUID | None,
) -> list[Any]:
    filters: list[Any] = [
        ordinary_run(),
        AgentRun.workspace_id == workspace_id,
        AgentRun.started_at >= start,
        AgentRun.started_at < end,
    ]
    if agent_version_id is not None:
        filters.append(AgentRun.agent_version_id == agent_version_id)
    return filters


def _cost_currency(value: Any) -> str | None:
    if value is None:
        return None
    currency = str(value).upper()
    return currency if currency in _CURRENCIES else currency[:3]


# Same grouping for the worker and the uncovered slices of a dashboard window.
# The outer join emits one zero-count row for a covered but empty hour.
# Bound each array, never sample latencies. Oversized groups use an empty
# array marker (no completed runs normally yields NULL). Readers recompute
# those hours from bounded chunks, including old oversized cached rows.
_DURATION_LIMIT = 4096
_HOUR_GROUP = """
SELECT r.agent_version_id, r.cost_currency AS currency, r.failure_code,
    count(r.id) AS runs,
    count(*) FILTER (WHERE r.status='SUCCEEDED') AS succeeded,
    count(*) FILTER (WHERE r.status='FAILED') AS failed,
    count(*) FILTER (WHERE r.status='CANCELLED') AS cancelled,
    count(*) FILTER (WHERE r.status='NEEDS_ATTENTION') AS needs_attention,
    CASE WHEN count(r.id) > {limit} THEN ARRAY[]::numeric[]
         ELSE array_agg(extract(epoch FROM r.completed_at-r.started_at)*1000)
              FILTER (WHERE r.completed_at IS NOT NULL AND {within_limit})
    END AS durations,
    sum(r.total_tokens) AS tokens, count(r.total_tokens) AS token_count,
    sum(r.total_input_tokens) AS input_tokens, count(r.total_input_tokens) AS input_count,
    sum(r.total_output_tokens) AS output_tokens, count(r.total_output_tokens) AS output_count,
    sum(r.total_cached_tokens) AS cached_tokens, count(r.total_cached_tokens) AS cached_count,
    sum(r.total_cached_tokens) FILTER (WHERE {sample}) AS cache_hits,
    sum(r.total_input_tokens) FILTER (WHERE {sample}) AS cache_prompt,
    count(*) FILTER (WHERE {sample}) AS cache_samples,
    sum(r.total_cost_amount) AS cost, count(r.total_cost_amount) AS cost_count,
    sum(r.total_cost_amount) FILTER (WHERE r.status='SUCCEEDED') AS successful_cost,
    count(r.total_cost_amount) FILTER (WHERE r.status='SUCCEEDED') AS successful_cost_count,
    count(r.total_cost_amount) FILTER (WHERE r.cost_is_estimate) AS estimated_count,
    count(r.total_cost_amount) FILTER (WHERE NOT r.cost_is_estimate) AS exact_count
FROM (VALUES (1)) AS seed(n)
LEFT JOIN LATERAL (
    SELECT r.id, r.agent_version_id, r.cost_currency, r.failure_code, r.status,
           r.completed_at, r.started_at, r.total_tokens, r.total_input_tokens,
           r.total_output_tokens, r.total_cached_tokens, r.model_step_count,
           r.total_cost_amount, r.cost_is_estimate,
           row_number() OVER (PARTITION BY r.agent_version_id, r.cost_currency, r.failure_code) AS n
    FROM agent_runs r
    WHERE r.workspace_id=:workspace
        AND r.started_at >= slice.lo AND r.started_at < slice.hi
        AND NOT EXISTS (SELECT FROM coach_bindings b WHERE b.thread_id=r.thread_id)
        AND NOT EXISTS (SELECT FROM coach_requests q WHERE q.thread_id=r.thread_id)
        {version_filter}
) r ON true
GROUP BY r.agent_version_id, r.cost_currency, r.failure_code {chunk}
"""
_CACHE_SAMPLE = """r.model_step_count >= 2 AND r.total_input_tokens > 0
    AND r.total_cached_tokens BETWEEN 0 AND r.total_input_tokens"""


def _hour_group(*, store: bool, version: bool = False) -> str:
    return _HOUR_GROUP.format(
        sample=_CACHE_SAMPLE,
        version_filter="AND r.agent_version_id=:version" if version else "",
        limit=_DURATION_LIMIT,
        within_limit=f"r.n <= {_DURATION_LIMIT}" if store else "true",
        chunk="" if store else f", (r.n-1)/{_DURATION_LIMIT}",
    )


async def _dashboard_snapshot(session: AsyncSession) -> None:
    # Pin all parts of a multi-query response before begin hooks issue RLS SQL.
    # Refresh uses a separate READ COMMITTED transaction for lock visibility.
    await session.connection(execution_options={"isolation_level": "REPEATABLE READ"})


async def missing_metric_hours(
    session: AsyncSession, workspace_id: UUID, start: datetime, end: datetime, batch_hours: int
) -> list[datetime]:
    """Discover closed gaps without acquiring locks on the batch."""
    if not 1 <= batch_hours <= 168:
        raise ValueError("Invalid hourly batch size")
    params = dict(workspace=workspace_id, start=start, end=end, batch=batch_hours)
    candidates = (
        await session.scalars(
            text("""
        SELECT h FROM generate_series(
            date_trunc('hour', CAST(:start AS timestamptz), 'UTC'),
            least(CAST(:end AS timestamptz), statement_timestamp()) - interval '1 hour',
            interval '1 hour') AS hours(h)
        WHERE h >= :start AND NOT EXISTS (
            SELECT FROM run_metrics_hourly WHERE workspace_id=:workspace AND hour_start=h
        )
        ORDER BY h DESC LIMIT :batch
    """),
            params,
        )
    ).all()
    return list(candidates)


async def refresh_run_metrics(
    session: AsyncSession,
    workspace_id: UUID,
    *,
    start: datetime,
    end: datetime,
    batch_hours: int = 24,
) -> int:
    """Fill missing closed UTC hours inside the caller's READ COMMITTED transaction."""
    start, end = normalize_window(start, end)
    if not 1 <= batch_hours <= 168:
        raise ValueError("Invalid hourly batch size")
    # An older transaction snapshot can miss a writer that committed before
    # we took the hour lock, leaving no later invalidation to repair the row.
    if await session.scalar(text("SHOW transaction_isolation")) != "read committed":
        raise RuntimeError("Hourly refresh requires READ COMMITTED")
    candidates = await missing_metric_hours(session, workspace_id, start, end, batch_hours)
    if not candidates:
        return 0
    # A fresh statement snapshot after taking the locks sees all prior commits.
    locked = (
        await session.scalars(
            text("""
        SELECT h FROM unnest(CAST(:hours AS timestamptz[])) AS hours(h)
        WHERE pg_try_advisory_xact_lock(hashtext(CAST(:workspace AS text)),
            CAST(extract(epoch FROM h)/3600 AS integer))
    """),
            dict(workspace=str(workspace_id), hours=candidates),
        )
    ).all()
    if not locked:
        return 0
    group = _hour_group(store=True)
    result = await session.scalars(
        text(f"""
        WITH inserted AS (
            INSERT INTO run_metrics_hourly
            SELECT CAST(:workspace AS uuid), slice.lo, g.*
            FROM (
                SELECT h AS lo, h+interval '1 hour' AS hi
                FROM unnest(CAST(:hours AS timestamptz[])) AS hours(h)
                WHERE NOT EXISTS (
                    SELECT FROM run_metrics_hourly
                    WHERE workspace_id=:workspace AND hour_start=h
                )
            ) slice
            CROSS JOIN LATERAL ({group}) g
            RETURNING hour_start
        )
        SELECT DISTINCT hour_start FROM inserted
    """),
        dict(workspace=workspace_id, hours=locked),
    )
    return len(result.all())


def _hourly_sql(
    query: str, workspace_id: UUID, start: datetime, end: datetime, version: UUID | None = None
):
    """Use one snapshot for coverage, stored groups and raw gaps (including both edges)."""
    group = _hour_group(store=False, version=version is not None)
    version_filter = "AND agent_version_id=:version" if version else ""
    statement = text(f"""
        WITH slices AS (
            SELECT h, greatest(h,:start) AS lo, least(h+interval '1 hour',:end) AS hi
            FROM generate_series(date_trunc('hour',CAST(:start AS timestamptz),'UTC'),
                 CAST(:end AS timestamptz),interval '1 hour') AS hours(h)
            WHERE h < :end
        ), covered AS MATERIALIZED (
            SELECT hour_start FROM run_metrics_hourly
            WHERE workspace_id=:workspace AND hour_start >= :start
            AND hour_start <= least(:end,statement_timestamp())-interval '1 hour'
            -- Historical aggregates have no thread provenance. Also a reservation
            -- can change independently of the agent_runs invalidation trigger.
            AND NOT EXISTS (SELECT FROM coach_bindings WHERE workspace_id=:workspace)
            AND NOT EXISTS (SELECT FROM coach_requests WHERE workspace_id=:workspace)
            GROUP BY hour_start
            HAVING bool_and(durations IS NULL OR
                            cardinality(durations) BETWEEN 1 AND {_DURATION_LIMIT})
        ), gaps AS MATERIALIZED (
            SELECT * FROM slices WHERE NOT EXISTS
                (SELECT FROM covered WHERE hour_start=slices.h)
        ), metrics AS (
            SELECT m.* FROM run_metrics_hourly m JOIN covered USING(hour_start)
            WHERE m.workspace_id=:workspace AND m.runs>0 {version_filter}
            UNION ALL
            SELECT CAST(:workspace AS uuid), slice.h, g.*
            FROM gaps slice
            CROSS JOIN LATERAL ({group}) g WHERE g.runs>0
        )
        {query}
    """)
    params = dict(workspace=workspace_id, start=start, end=end)
    if version:
        params["version"] = version
    return statement.bindparams(**params)


_SUMMARY = """
SELECT sum(succeeded) AS succeeded, sum(failed) AS failed, sum(cancelled) AS cancelled,
    sum(needs_attention) AS needs_attention,
    sum(succeeded+failed+cancelled+needs_attention) AS finished,
    sum(tokens)/nullif(sum(token_count),0) AS avg_tokens,
    sum(input_tokens)/nullif(sum(input_count),0) AS avg_input_tokens,
    sum(output_tokens)/nullif(sum(output_count),0) AS avg_output_tokens,
    sum(cached_tokens)/nullif(sum(cached_count),0) AS avg_cached_tokens,
    sum(cache_hits) AS cache_hits, sum(cache_prompt) AS cache_prompt,
    sum(cache_samples) AS cache_samples, sum(tokens) AS total_tokens,
    sum(token_count) AS known_usage_count, sum(runs-token_count) AS unknown_usage_count
FROM metrics
"""
_LATENCY = """
SELECT percentile_cont(0.5) WITHIN GROUP (ORDER BY ms) AS p50_duration,
       percentile_cont(0.95) WITHIN GROUP (ORDER BY ms) AS p95_duration,
       avg(ms) AS avg_duration, count(*) AS latency_sample_count
FROM metrics CROSS JOIN LATERAL unnest(durations) AS samples(ms)
"""
_COSTS = """
SELECT currency, sum(cost) AS total_cost, sum(cost)/sum(cost_count) AS avg_cost,
       sum(cost_count) AS known_cost_count, sum(successful_cost) AS successful_cost,
       sum(successful_cost_count) AS successful_cost_count,
       sum(estimated_count) AS estimated_count, sum(exact_count) AS exact_count
FROM metrics WHERE currency IS NOT NULL AND cost_count>0 GROUP BY currency ORDER BY currency
"""


_HOURLY_SUMMARY = f"""
SELECT totals.*, latency.*, prices.*
FROM ({_SUMMARY}) totals
CROSS JOIN ({_LATENCY}) latency
LEFT JOIN ({_COSTS}) prices ON true
ORDER BY prices.currency
"""


_BREAKDOWN = """
SELECT v.id, v.version_number, totals.*, latency.p95_latency, costs.cost_currency, costs.cost
FROM (
    SELECT agent_version_id, sum(runs) AS run_count, sum(succeeded) AS success_count,
        sum(failed) AS failed_count, sum(needs_attention) AS needs_attention_count,
        sum(tokens)/nullif(sum(token_count),0) AS avg_tokens
    FROM metrics GROUP BY agent_version_id
) totals
JOIN agent_versions v ON v.id=totals.agent_version_id AND v.workspace_id=:workspace
LEFT JOIN (
    SELECT agent_version_id, percentile_cont(0.95) WITHIN GROUP (ORDER BY ms) AS p95_latency
    FROM metrics CROSS JOIN LATERAL unnest(durations) AS samples(ms)
    GROUP BY agent_version_id
) latency ON latency.agent_version_id=v.id
LEFT JOIN (
    SELECT agent_version_id, currency AS cost_currency, sum(cost) AS cost
    FROM metrics WHERE currency IS NOT NULL AND cost_count>0
    GROUP BY agent_version_id,currency
) costs ON costs.agent_version_id=v.id
ORDER BY v.version_number,v.id,costs.cost_currency
"""


class MetricsQueryService:
    """Read-only, tenant-scoped aggregation service for M6-B."""

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        *,
        hourly_workspaces: tuple[UUID, ...] | None = None,
    ) -> None:
        self.session_factory = session_factory
        self.hourly_workspaces = frozenset(
            get_settings().run_metrics_hourly_workspaces
            if hourly_workspaces is None
            else hourly_workspaces
        )

    async def nav_counts(self, context: WorkspaceExecutionContext) -> dict[str, int]:
        """Lightweight operational badge counts for the persistent sidebar (1 DB roundtrip)."""
        workspace_id = _require_read(context)
        running_sub = (
            select(func.count(AgentRun.id))
            .where(
                ordinary_run(), AgentRun.workspace_id == workspace_id, AgentRun.status == "RUNNING"
            )
            .scalar_subquery()
        )
        pending_sub = (
            select(func.count(Approval.id))
            .join(AgentRun, AgentRun.id == Approval.run_id)
            .where(
                ordinary_run(),
                AgentRun.workspace_id == workspace_id,
                AgentRun.is_evaluation.is_(False),
                Approval.workspace_id == workspace_id,
                Approval.decision_status == "PENDING",
            )
            .scalar_subquery()
        )
        async with self.session_factory() as session:
            row = (await session.execute(select(running_sub, pending_sub))).one()
        return {
            "running_count": int(row[0] or 0),
            "approvals_pending": int(row[1] or 0),
        }

    async def summary(
        self,
        context: WorkspaceExecutionContext,
        *,
        start: datetime | None = None,
        end: datetime | None = None,
        agent_version_id: UUID | None = None,
    ) -> dict[str, Any]:
        workspace_id = _require_read(context)
        window_start, window_end = normalize_window(start, end)
        filters = _run_filters(workspace_id, window_start, window_end, agent_version_id)
        duration = _duration_ms_expr()

        # Only comparable, complete multi-round receipts enter either sum.
        cache_sample = (
            AgentRun.model_step_count >= 2,
            AgentRun.total_input_tokens > 0,
            AgentRun.total_cached_tokens >= 0,
            AgentRun.total_cached_tokens <= AgentRun.total_input_tokens,
        )
        run_statement: Select[Any] = select(
            func.count(AgentRun.id).filter(AgentRun.status == "SUCCEEDED").label("succeeded"),
            func.count(AgentRun.id).filter(AgentRun.status == "FAILED").label("failed"),
            func.count(AgentRun.id).filter(AgentRun.status == "CANCELLED").label("cancelled"),
            func.count(AgentRun.id)
            .filter(AgentRun.status == "NEEDS_ATTENTION")
            .label("needs_attention"),
            func.count(AgentRun.id).filter(AgentRun.status.in_(_FINISHED)).label("finished"),
            func.percentile_cont(0.5)
            .within_group(duration)
            .filter(AgentRun.completed_at.is_not(None))
            .label("p50_duration"),
            func.percentile_cont(0.95)
            .within_group(duration)
            .filter(AgentRun.completed_at.is_not(None))
            .label("p95_duration"),
            func.avg(duration).filter(AgentRun.completed_at.is_not(None)).label("avg_duration"),
            func.count(AgentRun.id)
            .filter(AgentRun.completed_at.is_not(None))
            .label("latency_sample_count"),
            func.avg(AgentRun.total_tokens)
            .filter(AgentRun.total_tokens.is_not(None))
            .label("avg_tokens"),
            func.avg(AgentRun.total_input_tokens)
            .filter(AgentRun.total_input_tokens.is_not(None))
            .label("avg_input_tokens"),
            func.avg(AgentRun.total_output_tokens)
            .filter(AgentRun.total_output_tokens.is_not(None))
            .label("avg_output_tokens"),
            func.avg(AgentRun.total_cached_tokens)
            .filter(AgentRun.total_cached_tokens.is_not(None))
            .label("avg_cached_tokens"),
            func.sum(AgentRun.total_cached_tokens).filter(*cache_sample).label("cache_hits"),
            func.sum(AgentRun.total_input_tokens).filter(*cache_sample).label("cache_prompt"),
            func.count(AgentRun.id).filter(*cache_sample).label("cache_samples"),
            func.sum(AgentRun.total_tokens)
            .filter(AgentRun.total_tokens.is_not(None))
            .label("total_tokens"),
            func.count(AgentRun.id)
            .filter(AgentRun.total_tokens.is_not(None))
            .label("known_usage_count"),
            func.count(AgentRun.id)
            .filter(AgentRun.total_tokens.is_(None))
            .label("unknown_usage_count"),
        ).where(*filters)

        current_run_statement = select(
            func.count(AgentRun.id).filter(AgentRun.status == "RUNNING").label("running"),
            func.count(AgentRun.id)
            .filter(AgentRun.status == "WAITING_APPROVAL")
            .label("waiting_approval"),
            func.count(AgentRun.id)
            .filter(AgentRun.status == "CANCEL_REQUESTED")
            .label("cancel_requested"),
            func.count(AgentRun.id)
            .filter(AgentRun.status == "NEEDS_ATTENTION")
            .label("needs_attention"),
        ).where(
            AgentRun.workspace_id == workspace_id,
            ordinary_run(),
            AgentRun.status.in_(
                ("RUNNING", "WAITING_APPROVAL", "CANCEL_REQUESTED", "NEEDS_ATTENTION")
            ),
        )
        if agent_version_id is not None:
            current_run_statement = current_run_statement.where(
                AgentRun.agent_version_id == agent_version_id
            )

        cost_statement = select(
            AgentRun.cost_currency.label("currency"),
            func.sum(AgentRun.total_cost_amount).label("total_cost"),
            func.avg(AgentRun.total_cost_amount).label("avg_cost"),
            func.count(AgentRun.id).label("known_cost_count"),
            func.sum(AgentRun.total_cost_amount)
            .filter(AgentRun.status == "SUCCEEDED")
            .label("successful_cost"),
            func.count(AgentRun.id)
            .filter(AgentRun.status == "SUCCEEDED")
            .label("successful_cost_count"),
            func.count(AgentRun.id)
            .filter(AgentRun.cost_is_estimate.is_(True))
            .label("estimated_count"),
            func.count(AgentRun.id)
            .filter(AgentRun.cost_is_estimate.is_(False))
            .label("exact_count"),
        ).where(
            *filters, AgentRun.total_cost_amount.is_not(None), AgentRun.cost_currency.is_not(None)
        )
        cost_statement = cost_statement.group_by(AgentRun.cost_currency).order_by(
            AgentRun.cost_currency
        )

        approval_filters = [
            Approval.workspace_id == workspace_id,
            Approval.run_id == AgentRun.id,
            ordinary_run(),
            AgentRun.workspace_id == workspace_id,
            AgentRun.started_at >= window_start,
            AgentRun.started_at < window_end,
        ]
        if agent_version_id is not None:
            approval_filters.append(AgentRun.agent_version_id == agent_version_id)
        approval_wait = func.extract("epoch", Approval.decided_at - Approval.created_at) * 1000
        approval_statement = (
            select(
                func.count(Approval.id).label("total"),
                func.count(Approval.id)
                .filter(Approval.decision_status == "PENDING")
                .label("pending"),
                func.count(Approval.id)
                .filter(Approval.decision_status == "APPROVED")
                .label("approved"),
                func.count(Approval.id)
                .filter(Approval.decision_status == "DENIED")
                .label("denied"),
                func.count(Approval.id)
                .filter(Approval.decision_status == "EXPIRED")
                .label("expired"),
                func.count(Approval.id)
                .filter(Approval.decision_status == "CANCELLED")
                .label("cancelled"),
                func.count(Approval.id)
                .filter(Approval.execution_status == "NOT_STARTED")
                .label("execution_not_started"),
                func.count(Approval.id)
                .filter(Approval.execution_status == "CLAIMED")
                .label("claimed"),
                func.count(Approval.id)
                .filter(Approval.execution_status == "SUCCEEDED")
                .label("succeeded"),
                func.count(Approval.id)
                .filter(Approval.execution_status == "FAILED")
                .label("failed"),
                func.count(Approval.id)
                .filter(Approval.execution_status == "UNKNOWN_OUTCOME")
                .label("unknown_outcome"),
                func.percentile_cont(0.5)
                .within_group(approval_wait)
                .filter(Approval.decided_at.is_not(None))
                .label("p50_wait"),
                func.percentile_cont(0.95)
                .within_group(approval_wait)
                .filter(Approval.decided_at.is_not(None))
                .label("p95_wait"),
                func.count(Approval.id)
                .filter(Approval.decided_at.is_not(None))
                .label("wait_sample_count"),
            )
            .select_from(Approval)
            .join(AgentRun, AgentRun.id == Approval.run_id)
            .where(*approval_filters)
        )

        unknown_statement = (
            select(func.count(Approval.id))
            .select_from(Approval)
            .join(
                AgentRun,
                and_(
                    AgentRun.workspace_id == Approval.workspace_id, AgentRun.id == Approval.run_id
                ),
            )
            .where(
                Approval.workspace_id == workspace_id,
                ordinary_run(),
                Approval.execution_status == "UNKNOWN_OUTCOME",
            )
        )
        if agent_version_id is not None:
            unknown_statement = unknown_statement.where(
                AgentRun.agent_version_id == agent_version_id
            )

        async with self.session_factory() as session:
            await _dashboard_snapshot(session)
            if workspace_id in self.hourly_workspaces:
                scope = (workspace_id, window_start, window_end, agent_version_id)
                # Share the materialized metrics CTE across totals, exact percentiles
                # and currencies. Preserve one totals row even without priced runs.
                combined = _hourly_sql(_HOURLY_SUMMARY, *scope)
                rows = (await session.execute(combined)).all()
                run_row = rows[0]
                cost_rows = [row for row in rows if row.currency is not None]
            else:
                run_row = (await session.execute(run_statement)).one()
                cost_rows = (await session.execute(cost_statement)).all()
            current_row = (await session.execute(current_run_statement)).one()
            approval_row = (await session.execute(approval_statement)).one()
            unknown_count = int((await session.execute(unknown_statement)).scalar_one() or 0)

        succeeded = int(run_row.succeeded or 0)
        failed = int(run_row.failed or 0)
        cancelled = int(run_row.cancelled or 0)
        needs_attention = int(run_row.needs_attention or 0)
        finished = int(run_row.finished or 0)
        currency_metrics: list[dict[str, Any]] = []
        for row in cost_rows:
            currency = _cost_currency(row.currency)
            if currency is None:
                continue
            successful_count = int(row.successful_cost_count or 0)
            successful_total = _decimal(row.successful_cost)
            currency_metrics.append(
                {
                    "currency": currency,
                    "total_cost": _decimal(row.total_cost),
                    "avg_cost_per_run": _decimal(row.avg_cost),
                    "cost_per_successful_run": (
                        successful_total / successful_count if successful_count else None
                    ),
                    "successful_cost_denominator": successful_count,
                    "known_cost_count": int(row.known_cost_count or 0),
                    "estimated_count": int(row.estimated_count or 0),
                    "exact_count": int(row.exact_count or 0),
                }
            )

        single_currency = currency_metrics[0] if len(currency_metrics) == 1 else None
        return {
            "window": {"from": window_start, "to": window_end},
            "finished_runs": {
                "succeeded": succeeded,
                "failed": failed,
                "cancelled": cancelled,
                "needs_attention": needs_attention,
                "denominator": finished,
            },
            "success_rate": _rate(succeeded, finished),
            "failure_rate": _rate(failed, finished),
            "cancelled_rate": _rate(cancelled, finished),
            "needs_attention_rate": _rate(needs_attention, finished),
            "latency": {
                "p50_ms": _float(run_row.p50_duration),
                "p95_ms": _float(run_row.p95_duration),
                "avg_ms": _float(run_row.avg_duration),
                "sample_count": int(run_row.latency_sample_count or 0),
            },
            "usage": {
                "avg_tokens_per_run": _float(run_row.avg_tokens),
                "avg_input_tokens": _float(run_row.avg_input_tokens),
                "avg_output_tokens": _float(run_row.avg_output_tokens),
                "avg_cached_tokens": _float(run_row.avg_cached_tokens),
                "multi_round_cache_sample_count": int(run_row.cache_samples or 0),
                "multi_round_cache_hit_rate": (
                    round(int(run_row.cache_hits) / int(run_row.cache_prompt), 6)
                    if run_row.cache_prompt
                    else None
                ),
                "total_tokens": int(run_row.total_tokens)
                if run_row.total_tokens is not None
                else None,
                "known_usage_count": int(run_row.known_usage_count or 0),
                "unknown_usage_count": int(run_row.unknown_usage_count or 0),
            },
            "cost": {
                "currency": single_currency["currency"] if single_currency else None,
                "total_cost": single_currency["total_cost"] if single_currency else None,
                "avg_cost_per_run": single_currency["avg_cost_per_run"]
                if single_currency
                else None,
                "cost_per_successful_run": (
                    single_currency["cost_per_successful_run"] if single_currency else None
                ),
                "successful_cost_denominator": (
                    single_currency["successful_cost_denominator"] if single_currency else 0
                ),
                "estimated_count": sum(item["estimated_count"] for item in currency_metrics),
                "exact_count": sum(item["exact_count"] for item in currency_metrics),
                "mixed_currency": len(currency_metrics) > 1,
                "currencies": currency_metrics,
            },
            "current": {
                "running_count": int(current_row.running or 0),
                "waiting_approval_count": int(current_row.waiting_approval or 0),
                "cancel_requested_count": int(current_row.cancel_requested or 0),
                "needs_attention_count": int(current_row.needs_attention or 0),
                "unknown_outcome_action_count": unknown_count,
            },
            "approvals": {
                "approval_total": int(approval_row.total or 0),
                "pending": int(approval_row.pending or 0),
                "approved": int(approval_row.approved or 0),
                "denied": int(approval_row.denied or 0),
                "expired": int(approval_row.expired or 0),
                "cancelled": int(approval_row.cancelled or 0),
                "execution_not_started": int(approval_row.execution_not_started or 0),
                "claimed": int(approval_row.claimed or 0),
                "succeeded": int(approval_row.succeeded or 0),
                "failed": int(approval_row.failed or 0),
                "unknown_outcome": int(approval_row.unknown_outcome or 0),
                "wait_latency": {
                    "p50_ms": _float(approval_row.p50_wait),
                    "p95_ms": _float(approval_row.p95_wait),
                    "sample_count": int(approval_row.wait_sample_count or 0),
                },
            },
        }

    async def failure_analytics(
        self,
        context: WorkspaceExecutionContext,
        *,
        start: datetime | None = None,
        end: datetime | None = None,
        category: str | None = None,
        limit: int = 50,
        agent_version_id: UUID | None = None,
    ) -> dict[str, Any]:
        workspace_id = _require_read(context)
        window_start, window_end = normalize_window(start, end)
        if not 1 <= limit <= 100:
            raise AgentHubError(
                "INVALID_OBSERVABILITY_LIMIT", "The limit must be between 1 and 100.", 422
            )
        normalized_category = category.upper() if category else None
        allowed_categories = {
            "MODEL",
            "KNOWLEDGE",
            "TOOL",
            "APPROVAL",
            "ACTION",
            "RUNTIME",
            "AUTH/TENANT",
            "UNKNOWN",
        }
        if normalized_category and normalized_category not in allowed_categories:
            raise AgentHubError("INVALID_FAILURE_CATEGORY", "The failure category is invalid.", 422)
        filters = _run_filters(workspace_id, window_start, window_end, agent_version_id)
        code_statement = (
            select(AgentRun.failure_code, func.count(AgentRun.id).label("count"))
            .where(*filters, AgentRun.failure_code.is_not(None))
            .group_by(AgentRun.failure_code)
            .order_by(func.count(AgentRun.id).desc(), AgentRun.failure_code)
            .limit(1000)
        )
        approval_join = and_(
            Approval.workspace_id == AgentRun.workspace_id,
            Approval.run_id == AgentRun.id,
            Approval.execution_status == "UNKNOWN_OUTCOME",
        )
        failure_statement = (
            select(
                AgentRun,
                AgentVersion.version_number,
                Approval.id.label("approval_id"),
                Approval.logical_action_id,
                Approval.tool_identity,
                Approval.execution_status,
                Approval.failure_code.label("action_failure_code"),
            )
            .join(
                AgentVersion,
                and_(
                    AgentVersion.workspace_id == AgentRun.workspace_id,
                    AgentVersion.id == AgentRun.agent_version_id,
                ),
            )
            .outerjoin(Approval, approval_join)
            .where(*filters, AgentRun.failure_code.is_not(None))
            .order_by(AgentRun.completed_at.desc().nullslast(), AgentRun.started_at.desc())
            .limit(min(500, limit * 5))
        )
        # Push the category into SQL so the fetch window is filled with rows
        # the caller can actually use. The prefix match is a deliberate
        # superset: classify_failure stays authoritative below, and categories
        # without a prefix shape (UNKNOWN) fall back to in-Python filtering.
        if normalized_category:
            prefixes = category_sql_prefixes(normalized_category)
            if prefixes:
                failure_statement = failure_statement.where(
                    or_(
                        *(
                            func.upper(AgentRun.failure_code).like(f"{prefix}%")
                            for prefix in prefixes
                        )
                    )
                )
        async with self.session_factory() as session:
            await _dashboard_snapshot(session)
            if workspace_id in self.hourly_workspaces:
                code_statement = _hourly_sql(
                    """
                    SELECT failure_code,sum(runs) AS count FROM metrics
                    WHERE failure_code IS NOT NULL GROUP BY failure_code
                    ORDER BY count DESC,failure_code LIMIT 1000
                """,
                    workspace_id,
                    window_start,
                    window_end,
                    agent_version_id,
                )
            code_rows = (await session.execute(code_statement)).all()
            failure_rows = (await session.execute(failure_statement)).all()

        category_counts: dict[str, int] = defaultdict(int)
        top_codes: dict[str, list[dict[str, Any]]] = defaultdict(list)
        total_failures = sum(int(row.count or 0) for row in code_rows)
        for row in code_rows:
            failure_category = classify_failure(row.failure_code) or "UNKNOWN"
            count = int(row.count or 0)
            category_counts[failure_category] += count
            if len(top_codes[failure_category]) < 10:
                top_codes[failure_category].append(
                    {"failure_code": row.failure_code, "count": count}
                )

        items: list[dict[str, Any]] = []
        seen: set[UUID] = set()
        for row in failure_rows:
            run = row[0]
            failure_category = classify_failure(run.failure_code) or "UNKNOWN"
            if normalized_category and failure_category != normalized_category:
                continue
            if run.id in seen:
                continue
            seen.add(run.id)
            items.append(
                {
                    "run_id": run.id,
                    "agent_version_id": run.agent_version_id,
                    "agent_version_number": int(row[1]),
                    "status": run.status,
                    "failure_category": failure_category,
                    "failure_code": run.failure_code,
                    "started_at": run.started_at,
                    "completed_at": run.completed_at,
                    "duration_ms": (
                        round(max((run.completed_at - run.started_at).total_seconds() * 1000, 0), 3)
                        if run.completed_at is not None
                        else None
                    ),
                    "tool_call_count": run.tool_call_count,
                    "approval_id": row.approval_id,
                    "logical_action_id": row.logical_action_id,
                    "tool_identity": row.tool_identity,
                    "execution_status": row.execution_status,
                    "action_failure_code": row.action_failure_code,
                }
            )
            if len(items) >= limit:
                break

        categories = [
            {
                "failure_category": name,
                "count": count,
                "percentage": round(count / total_failures, 6) if total_failures else None,
                "top_failure_codes": top_codes.get(name, []),
            }
            for name, count in sorted(category_counts.items(), key=lambda item: (-item[1], item[0]))
        ]
        return {
            "window": {"from": window_start, "to": window_end},
            "total_failure_runs": total_failures,
            "categories": categories,
            "items": items,
        }

    async def agent_version_breakdown(
        self,
        context: WorkspaceExecutionContext,
        *,
        start: datetime | None = None,
        end: datetime | None = None,
    ) -> dict[str, Any]:
        workspace_id = _require_read(context)
        window_start, window_end = normalize_window(start, end)
        # Version totals and percentiles span *all* currencies. Grouping the
        # full projection by currency used to keep only the first group's totals.
        if workspace_id in self.hourly_workspaces:
            statement = _hourly_sql(_BREAKDOWN, workspace_id, window_start, window_end)
        else:
            statement = text(f"""
                WITH metrics AS (
                    SELECT g.*
                    FROM (SELECT CAST(:start AS timestamptz) AS lo,
                                 CAST(:end AS timestamptz) AS hi) slice
                    CROSS JOIN LATERAL ({_hour_group(store=False)}) g WHERE g.runs>0
                )
                {_BREAKDOWN}
            """).bindparams(start=window_start, end=window_end, workspace=workspace_id)
        async with self.session_factory() as session:
            rows = (await session.execute(statement)).all()
        merged: dict[UUID, dict[str, Any]] = {}
        for row in rows:
            item = merged.setdefault(
                row.id,
                {
                    "agent_version_id": row.id,
                    "version_number": int(row.version_number),
                    "run_count": int(row.run_count or 0),
                    "success_count": int(row.success_count or 0),
                    "failed_count": int(row.failed_count or 0),
                    "needs_attention_count": int(row.needs_attention_count or 0),
                    "p95_latency_ms": _float(row.p95_latency),
                    "avg_tokens": _float(row.avg_tokens),
                    "cost_by_currency": [],
                },
            )
            currency = _cost_currency(row.cost_currency)
            if currency and row.cost is not None:
                item["cost_by_currency"].append(
                    {"currency": currency, "total_cost": _decimal(row.cost)}
                )
        return {"window": {"from": window_start, "to": window_end}, "items": list(merged.values())}

    async def timeseries(
        self,
        context: WorkspaceExecutionContext,
        *,
        start: datetime | None = None,
        end: datetime | None = None,
        bucket: str = "day",
        agent_version_id: UUID | None = None,
    ) -> dict[str, Any]:
        workspace_id = _require_read(context)
        window_start, window_end = normalize_window(start, end)
        if bucket not in {"day", "hour"}:
            raise AgentHubError("INVALID_OBSERVABILITY_BUCKET", "Bucket must be day or hour.", 422)
        if bucket == "hour" and window_end - window_start > timedelta(days=2):
            raise AgentHubError(
                "INVALID_OBSERVABILITY_BUCKET", "Hourly data is limited to 48 hours.", 422
            )
        filters = _run_filters(workspace_id, window_start, window_end, agent_version_id)
        bucket_expr = func.date_trunc(bucket, AgentRun.started_at, "UTC").label("bucket")
        statement = (
            select(
                bucket_expr,
                func.count(AgentRun.id).label("runs"),
                func.count(AgentRun.id).filter(AgentRun.status == "SUCCEEDED").label("succeeded"),
                func.count(AgentRun.id).filter(AgentRun.status == "FAILED").label("failed"),
                func.count(AgentRun.id)
                .filter(AgentRun.status == "NEEDS_ATTENTION")
                .label("needs_attention"),
                func.sum(AgentRun.total_tokens)
                .filter(AgentRun.total_tokens.is_not(None))
                .label("tokens"),
            )
            .where(*filters)
            .group_by(bucket_expr)
            .order_by(bucket_expr)
        )
        cost_bucket = func.date_trunc(bucket, AgentRun.started_at, "UTC").label("bucket")
        cost_statement = (
            select(
                cost_bucket,
                AgentRun.cost_currency,
                func.sum(AgentRun.total_cost_amount).label("cost"),
            )
            .where(
                *filters,
                AgentRun.cost_currency.is_not(None),
                AgentRun.total_cost_amount.is_not(None),
            )
            .group_by(cost_bucket, AgentRun.cost_currency)
            .order_by(cost_bucket, AgentRun.cost_currency)
        )
        async with self.session_factory() as session:
            await _dashboard_snapshot(session)
            if workspace_id in self.hourly_workspaces:
                scope = (workspace_id, window_start, window_end, agent_version_id)
                statement = _hourly_sql(
                    """
                    SELECT date_trunc(:grain,hour_start,'UTC') AS bucket,
                        sum(runs) AS runs, sum(succeeded) AS succeeded,
                        sum(failed) AS failed, sum(needs_attention) AS needs_attention,
                        sum(tokens) AS tokens
                    FROM metrics GROUP BY 1 ORDER BY 1
                """,
                    *scope,
                ).bindparams(grain=bucket)
                cost_statement = _hourly_sql(
                    """
                    SELECT date_trunc(:grain,hour_start,'UTC') AS bucket,
                        currency AS cost_currency,sum(cost) AS cost
                    FROM metrics WHERE currency IS NOT NULL AND cost_count>0
                    GROUP BY 1,2 ORDER BY 1,2
                """,
                    *scope,
                ).bindparams(grain=bucket)
            rows = (await session.execute(statement)).all()
            cost_rows = (await session.execute(cost_statement)).all()
        costs: dict[datetime, list[dict[str, Any]]] = defaultdict(list)
        for row in cost_rows:
            currency = _cost_currency(row.cost_currency)
            if currency:
                costs[row.bucket].append({"currency": currency, "total_cost": _decimal(row.cost)})
        return {
            "window": {"from": window_start, "to": window_end},
            "bucket": bucket,
            "items": [
                {
                    "bucket": row.bucket,
                    "runs": int(row.runs or 0),
                    "succeeded": int(row.succeeded or 0),
                    "failed": int(row.failed or 0),
                    "needs_attention": int(row.needs_attention or 0),
                    "tokens": int(row.tokens) if row.tokens is not None else None,
                    "cost_by_currency": costs.get(row.bucket, []),
                }
                for row in rows
            ],
        }


__all__ = ["MetricsQueryService", "normalize_window", "refresh_run_metrics"]
