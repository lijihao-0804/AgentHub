# PLAT-07 hourly Run metrics

## Enable for selected workspaces

Hourly storage starts at Alembic revision `0094_run_metrics_hourly` on PostgreSQL 15+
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

## Deploy or revert the 0096 update guard

The query code also runs on 0095. Revision `0096_metrics_update_guard` changes only
the triggers on `agent_runs`. No backfill, new grants, API startup changes or
workspace configuration changes are needed. Schedule a DDL window because trigger
DDL can wait for active writers and block other writes. Check the target database
and current revision with the deployment owner before running a migration.

From `0095_online_policy_publication`, apply the guard in the deployment step.

```sh
python -m alembic current
python -m alembic upgrade 0096_metrics_update_guard
python -m alembic current
```

For earlier databases, review and apply the intervening migrations first.
For databases already beyond 0096, follow the current release procedure.
Inspect the installed definitions in the application schema.

```sql
SELECT tgname, tgenabled, pg_get_triggerdef(oid)
FROM pg_trigger
WHERE tgrelid = 'agent_runs'::regclass AND NOT tgisinternal
  AND tgname IN ('invalidate_run_metrics_hourly', 'invalidate_run_metrics_hourly_update')
ORDER BY tgname;
```

Expect two enabled triggers. The first handles INSERT and DELETE. The second
checks the 14 columns from 0094 with null-safe `IS DISTINCT FROM` comparisons.
Only an unchanged projection skips invalidation. Both use the original
invoker function, transaction locks and RLS policies. Refresh must stay at
READ COMMITTED. Multi-query dashboard reads use REPEATABLE READ.

To revert **only the guard**, confirm the database is at exactly 0096, then run
the following in a DDL window and repeat the definition check.

```sh
python -m alembic downgrade 0095_online_policy_publication
python -m alembic current
```

Expect the single original INSERT/DELETE/UPDATE OF trigger. This preserves
hourly rows, workspace policies and all source data. Reapply 0096 to restore
the guard. Rolling back the schema leaves the combined summary query in place.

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
Removing hourly storage is a separate destructive operation. Disable all hourly
reads and jobs and drain workers. Only from exactly `0094_run_metrics_hourly`
does a downgrade to `0093_run_subtasks` remove just the hourly trigger, function
and derived table. Source Run rows are retained. Downgrading from 0096 directly
to 0093 would also undo the unrelated 0095 publication migration.

## Reproduce the PostgreSQL measurements

From the repository root use the project Python 3.12 environment with test
dependencies, Docker CLI, a local Unix socket or Windows named pipe context,
and a cached Linux image named `postgres:16-alpine`. The command reuses the
integration test seed helpers. It never accepts a target database URL.

```sh
python -m scripts.benchmark_run_metrics
python -m scripts.benchmark_run_metrics --rows 100000
python -m scripts.benchmark_run_metrics --rows 1000000 --plans /path/to/new-plans.json
```

The default is 10,000 rows and console output only. For `--plans`, choose a
new file in an existing directory outside the checkout. The JSON contains
`EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON)` plans from statement replays that
are rolled back. Replays can warm caches. Each invocation creates one labeled
container with a random database, password and loopback port. Cleanup removes
only that container and its anonymous volume, including on handled failure.
After a hard kill, inspect `docker ps -a --filter label=agenthub.metrics.benchmark`
and verify the exact container ID belongs to the interrupted run before removal.

The million-row run first measures 100,000 rows, then grows the same database.
Each closed UTC hour contains 10,000 synthetic successes in one workspace,
version and currency. Expect several minutes and allow extra disk for WAL
and temporary sorting beyond the roughly 670 MB table with indexes.

- Each stage compares full direct, covered and uncovered summaries and times
  five reads per path and five full refreshes including commit. The synthetic
  latency distribution has p50 499.5 ms and p95 949.05 ms. These values describe
  Run durations. The timing lines measure database operations.
- Six alternating pairs compare the previous split SQL and combined SQL for
  totals, latency and costs. The benchmark checks equal results. Examine the
  main aggregate's `agent_runs` scan loops. Expect zero when covered and one
  per missing hour for the combined query. Current status still queries live data.
- Each stage runs 0095, 0096, rollback and re-upgrade. Each phase measures 20
  committed batches of 1,000 rows per update type. For +0 expect invalidation
  calls of 1000, 0, 1000, 0 and retained coverage only on 0096. For +1 expect
  1000 calls and a missing hour every time. Refresh and compare against direct
  reads after each phase. The benchmark fails on a mismatch.
- Throughput counts complete operations per second. Nearest-rank p95 is the
  maximum for five or six samples. Repeated writes touch the same pages.
  Cache state, dead tuples, JIT and host contention can change timings.

In the original local PG16 million-row run, median split/combined SQL took
1,757/1,326 ms covered and 3,051/2,043 ms uncovered. The first 0095/0096
comparison took 56/45 ms for unchanged batches and 62/65 ms for changed
batches. Actual changes showed no consistent speedup. These observations
are workload-specific. The benchmark uses the disposable owner. Test tenant
visibility and concurrent refresh separately with the isolated integration
suites in `test_workspace_rls.py` and `test_plat07_hourly.py`.

## Concurrent reader, writer and refresh check

```sh
python -m scripts.benchmark_run_metrics --concurrent --rows 1000000 --reads 20
python -m pytest -q tests/unit/test_benchmark_run_metrics.py
```

Concurrent mode runs only the requested scale, without EXPLAIN replays or
`--plans`. It caps the disposable container at two CPUs and 1.5 GiB of memory.
Both modes create a dedicated Docker bridge with the container label and
remove it after container cleanup. After a hard kill, check
`docker network ls --filter label=agenthub.metrics.benchmark` for an orphan
belonging to that run.

Before timing, a separate transaction holds ROW EXCLUSIVE on agent_runs.
The 0096 upgrade must hit SQLSTATE 55P03 with a 300 ms lock timeout and
leave 0095 current. The measured duration includes Alembic startup.
After release, upgrade, downgrade and reapply must yield 0, 1 and 0 missing
hours respectively after an unchanged 1,000-row update.

A barrier starts one full-window hourly summary reader, one writer adding
one token to the same 1,000 rows per transaction and two refresh workers.
Writers pause 80 ms and refreshers 30 ms between operations. Stop after
the requested minimum reads and at least one commit and one successful
refill. The concurrent-only `--reads` accepts a positive integer and defaults
to five. The competition timeout stays at 300 s. Each snapshot must retain the run count and
match a whole batch between commits known at read start and writes started
by read completion. The average must agree with the total. After draining,
refresh again, require zero further work and compare the entire summary
with direct SQL-backed metrics and the exact expected token sum.

Throughput uses shared elapsed time including pacing and drain. Latency
excludes pacing. Refresh calls include skips and empty scans. SQLAlchemy
execution errors during competition are counted and fail the run. The
expected DDL timeout is separate. Per-read pairs count commits and refresh
calls completed during each full-window read. A fifth task samples pending
advisory locks in this database about every 100 ms. Positive samples can
repeat a wait or miss short waits. Nonblocking lock misses never queue.
Zero-fill calls include already-covered hours and cannot measure lock
conflicts alone. The database deadlock counter covers the disposable
database lifetime through the observation. With 20 reads, nearest-rank
p95 is the 19th sorted duration. The maximum is reported separately.

One shared Docker Desktop run with one million rows took 15.311 s for
competition. Five reads, 50 committed batches and 566 refresh calls
(49 hours filled) yielded 0.33, 3.27 and 36.97 operations/s respectively.
Nearest-rank p50/p95 in ms were 2941/3450, 215/364 and 12/73. Zero statements
failed during competition. Final usage was 20,050,000 tokens. Reader p95
is the maximum of five samples. This single hot hour on an owner connection
does not establish production capacity, RLS performance or a change in
speed relative to sequential measurements.

A second million-row run using `--reads 20` lasted 28.955 s under competition.
Each read overlapped 6–8 completed write transactions and 60–84 completed
refresh calls. Shared-host timings vary between runs.

| Operation | Count | ops/s | p50 ms | p95 ms | Max ms |
|---|---:|---:|---:|---:|---:|
| Full-window summary | 20 | 0.69 | 1426.132 | 1647.737 | 1839.333 |
| 1,000-row commit | 132 | 4.56 | 137.780 | 189.822 | 274.461 |
| Refresh | 1362 | 47.04 | 6.973 | 33.541 | 116.470 |

There were no statement failures during competition, no reported deadlocks
and no advisory waiters in 290 samples. Of 1,362 refreshes, 131 refilled
the hot hour. One final refill after drain restored coverage. All snapshots
passed and the final summary matched direct reads at 20,132,000 tokens.
The separate DDL lock timeout took 395 ms including startup.
