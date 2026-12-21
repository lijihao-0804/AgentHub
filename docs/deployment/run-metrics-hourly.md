# PLAT-07 hourly Run metrics

## Enable for selected workspaces

Deploy Alembic revision `0094_run_metrics_hourly` after `0093_run_subtasks` on PostgreSQL 15+
(the unique index uses `NULLS NOT DISTINCT`). Use a deployment owner and the normal
READ COMMITTED isolation level. No schema setup occurs on API startup.

Set the same environment on API, Celery Beat and worker processes and restart them.
Replace the example UUID with an existing workspace.

```dotenv
AGENTHUB_RUN_METRICS_HOURLY_WORKSPACES=["9b082fe8-5200-45aa-b704-cbf287628962"]
AGENTHUB_RUN_METRICS_HOURLY_BATCH_HOURS=24
```

An omitted or empty list keeps reads on the direct path and schedules no refresh.
The dashboard service reads the process settings through `get_settings()`.
Tests or embedded callers can pass `hourly_workspaces` directly to
`MetricsQueryService`. The batch size accepts 1 through 168 hours.

Beat sends `agenthub.refresh_run_metrics_hourly` once a minute per configured
workspace. The consumer rechecks the allowlist. With workspace RLS enabled, the
worker also looks up the persisted workspace and uses the scoped tenant session.
The hourly policy follows the effective RLS state of `agent_runs`. Provision
SELECT on the hourly table for readers, SELECT and DELETE for Run writers
(the invalidation trigger runs as the caller), and SELECT, INSERT and DELETE for
the refresh role. Apply those grants to the actual tenant login when using
[workspace RLS](workspace-rls.md). Keep the migration owner separate.

## Coverage and freshness

Each refresh fills missing closed UTC hours in the last 90 days, newest first,
and removes older summaries for that workspace. With no contention and a
24-hour batch, 90 days take 90 batches. A covered empty hour has a zero-count
row. Monitor progress using a trusted workspace parameter in a scoped session.

```sql
SELECT count(DISTINCT hour_start) AS covered_hours,
       min(hour_start) AS oldest_hour, max(hour_start) AS newest_hour
FROM run_metrics_hourly
WHERE workspace_id = :workspace_id;
```

Windows are half-open and use Run start time. Missing, invalidated, current
and partially selected hours read their exact source slices. Approval metrics,
current counts, navigation badges and individual failure details stay live.
Failure counts, usage, Run status, cost, trends and version totals use the
hourly groups. Version totals include all currencies. Monetary totals stay
separate by currency.

The CE-05 ratio divides summed cached tokens by summed input tokens for
comparable multi-round receipts only. Nullable measures keep independent
denominators. Exact percentiles require the original latency distribution.
The table stores numeric duration arrays, never prompts or responses.
Percentile queries still sort the selected duration samples. Budget storage
and PostgreSQL work memory accordingly.

After migration, relevant Run writes take transaction-scoped shared advisory
locks and invalidate the affected workspace hours, even if scheduling is off.
The worker skips busy hours using nonblocking exclusive locks. A late terminal
update, deletion or moved start time therefore falls back to live rows until
the next successful refresh. Concurrent duplicate refreshes cannot add counts.
Large backfills can delay writers to those same hours. Reduce the batch size
if necessary. Keep triggers enabled. After an out-of-band restore or TRUNCATE,
delete affected summaries before re-enabling reads.

## Disable or roll back

Remove the workspace UUID from all three processes and restart. Already queued
jobs check the worker configuration before writing. Disabled workspaces stop
aging out automatically. To reclaim storage, delete the workspace's hourly
rows in an authorized maintenance transaction after draining in-flight jobs.
For a schema rollback, disable all hourly reads and jobs, drain workers, then
downgrade to `0093_run_subtasks`. The downgrade removes the trigger, function
and derived table. Source Run rows are retained.
