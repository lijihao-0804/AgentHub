# PLAT-05 workspace isolation on PostgreSQL

Revision `0091_workspace_rls` follows `0090_mcp_context_policy`. The default
migration installs dormant policies. Runtime enforcement is opt-in. Plan a
drained cutover because old processes may lose access as soon as RLS is active.

## Scope and trust

Use migrations through `0112_knowledge_retention` plus the explicit checkpoint bootstrap.
The current model has 100 relations with a workspace column. The switch covers
97 ordinary tables, including blind reviews, and two special bootstrapping
tables. The hourly aggregate has its own policy tied to `agent_runs`.
The three checkpoint tables use a separate restrictive guard tied to that
same switch. A dedicated owner installs the guards in the public and
langgraph_checkpoint schemas. Other schema layouts need a separate review.
Coach still verifies individual learners within a workspace.
The identity-free `voice_daily_totals` row serializes UTC-day reservations
across workspaces. Only the trusted gateway needs read, insert and update
access to this counter. No report endpoint returns it. See [voice](voice.md).
Continue application filters and permission checks everywhere. Vector indexes,
object storage and organization-only tables need separate controls.
The custom setting protects against missing SQL predicates. A client allowed
to run arbitrary SQL can change its own setting. Protect the broker and DSNs.

FastAPI resolves existing principal and membership dependencies first. The
shared authorization transaction is rebound immediately. Streams and new
sessions inherit the verified workspace. Each top-level transaction uses
parameterized `set_config('app.workspace_id', ..., true)`. Before workspace
selection, authenticated actors can read their own membership. Management
operations must bind a verified membership scope. Audit append has a separate
bootstrap path. Neither grants access to ordinary tenant rows.

Worker tasks resolve durable ownership through fixed ID lookups. A supplied
workspace must match the result. Resume also verifies the approval/run pair.
The task's existing RBAC and lease checks still apply. Retention and vector GC
require operator opt-in and a persisted workspace. Notifications resolve a
single configured destination per task. Judge drift verifies its workspace
list. Only explicitly registered maintenance jobs may use broader authority.
Vector previews require the additional visibility checks in the worker.
Register new job kinds before rollout. Unknown tasks and failed queries stop
execution. Never pass a raw message UUID as trusted scope.

## Provisioning

Use a separate deployment owner for Alembic and checkpoint setup. Have the DBA
provision three distinct logins using the secret manager. Use NOSUPERUSER,
NOBYPASSRLS, NOCREATEROLE, NOCREATEDB and NOREPLICATION. Grant no ownership,
role switching, TRUNCATE, schema creation or cross-role memberships. Restrict
PUBLIC privileges and keep search_path on trusted schemas. Allow CONNECT and
schema USAGE as needed. Neither migration nor application creates logins.

* `agenthub_workspace` needs ordinary application DML, including authorization,
  invitation and audit writes. Grant access to the checkpoint tables according
  to the adapter's read and write operations. Keep DDL with the deployment owner.
* `agenthub_worker` needs only the DML required by enabled maintenance jobs.
  Its policy permits access across workspaces. Keep its credential off API hosts.
* `agenthub_control` is solely for worker ownership resolution. Its policy can
  read across workspaces. Limit grants to the following lookup columns in the
  application schema. Do not grant write access.

```sql
GRANT SELECT (id, workspace_id) ON agent_runs, evaluation_experiment_runs,
  evaluation_scoring_runs, ingestion_jobs, wiki_compilations TO agenthub_control;
GRANT SELECT (id, workspace_id, run_id) ON approvals TO agenthub_control;
GRANT SELECT (id) ON workspaces TO agenthub_control;
```

The hourly invalidation trigger runs with the caller's privileges, even
when periodic aggregation is off. Every role that updates the tracked Run
columns must be able to invalidate stale hours. On an installation with both
runtime writers, include these grants alongside the ordinary application grants.
The second grant supports exclusion of Coach threads from aggregates.

```sql
GRANT SELECT, DELETE ON public.run_metrics_hourly TO agenthub_workspace, agenthub_worker;
GRANT SELECT(thread_id, workspace_id) ON public.coach_bindings, public.coach_requests
  TO agenthub_workspace, agenthub_worker;
```

Only enable the periodic writer after granting INSERT on the hourly table.
Review the actual scheduled jobs before provisioning the worker.

## Online sample recovery

`agenthub.reconcile_online_samples` runs every minute with no task arguments.
With RLS enabled, discovery uses the maintenance login. Include this read
grant in the deployment plan for the application schema.

```sql
GRANT SELECT (workspace_id, status, sample_rate_bps)
  ON evaluation_online_policies TO agenthub_worker;
```

The worker selects published policies with a positive sampling rate. All
candidate selection, exclusions and sample writes use the scoped
`agenthub_workspace` login. Include reads of evaluation bindings, case
results, episode turns and Run steps in its ordinary application grants.
The maintenance login needs no access to sample content for this job.
Run the [origin index migration](evaluation-origin-index.md) in a maintenance
window before enabling the new worker at scale.

Deploy workers before the updated Beat schedule. Verify recovery by dropping
one synthetic terminal notification on an isolated queue, then checking for
one scored sample and no duplicates on replay. Check that a pre-publication
Run and an evaluation Run remain absent. To pause recovery, stop scheduling
this job and let outstanding work drain. Normal terminal delivery continues.

Each sweep visits up to eight workspaces and one page of 100 Run/policy pairs
per workspace. A Redis lease serializes sweeps. Cursors last 24 hours and a
completed scan cools down for five minutes. Redis loss can cause rescans.
Monitor task failures, reconciliation duration and the age of the oldest
eligible missing sample. Sustained backlog or repeated failure of a page
can exceed the 24-hour lookback. Older gaps require separate review.
The page size limits candidates returned, not PostgreSQL rows scanned.

## Cutover

1. Rehearse on a disposable database. With runtime opt-in off, use the owner
   DSN for `alembic upgrade head`, then run `python -m scripts.bootstrap_checkpoint`.
   Bootstrap is required on existing installations too. Verify the three
   checkpoint guards and application role grants before switching traffic.
   Never grant the application role ownership or write access to the schemas.
2. Drain API requests, streams and worker jobs. Pause producers and beat.
   Activate from the repository root in the deployment environment using the
   owner URL, with `AGENTHUB_WORKSPACE_RLS_ENABLED=false` for that process.
   For a first upgrade directly from 0090, the equivalent one-step command is
   `alembic -x workspace_rls=enable upgrade head`. Repeating an
   already-applied upgrade does not activate staged policies. Use this helper
   for the staged case with a trusted search path and all migrations applied.

```python
from sqlalchemy import create_engine
from packages.core.config.settings import get_settings
from packages.core.workspace_rls import set_enforcement

engine = create_engine(get_settings().database_sync_url)
try:
    with engine.begin() as connection:
        set_enforcement(connection, enabled=True)
finally:
    engine.dispose()
```

3. Set `AGENTHUB_WORKSPACE_RLS_ENABLED=true` on API and worker processes.
   Supply `AGENTHUB_DATABASE_URL` as the **agenthub_workspace** asyncpg URL
   on both. Set `AGENTHUB_PROCESS_ROLE=api` for API and `worker` for workers.
   Only workers require `AGENTHUB_RLS_CONTROL_DATABASE_URL` and
   `AGENTHUB_RLS_WORKER_DATABASE_URL`, respectively for **agenthub_control**
   and **agenthub_worker**. Use `postgresql+asyncpg://ROLE:SECRET@HOST:PORT/DB`
   with identical endpoint and database. Only the optional ssl query key is
   supported. Budget for three independent pools per worker process.
4. Start a canary API and worker. Check startup and readiness, confirm both
   workspaces return only their own datasets, test a denied request, a scoped
   job and a reconciliation. Verify no missing grants, then resume traffic.
   Production transactions check actual role, table visibility and policy
   generations. Each pool connection validates guard expressions again if the
   policy rows change. Verify predicates and permissions after PostgreSQL
   upgrades or operator DDL.

## Rollback

Drain again before changing access. With owner credentials, rerun the helper
with `enabled=False` to disable enforcement while retaining dormant policies.
This removes database isolation. Restore the prior application credentials and
turn the opt-in off together, restart all processes to discard pools, and
repeat authorization checks before resuming traffic. Never substitute an
elevated role for a failed workspace connection. If removing 0091 entirely,
downgrade from that revision to 0090 only after reviewing subsequent revisions
and any added policies. Leave unrelated migrations intact.

## Local verification

On Windows with Docker Desktop and cached `postgres:16-alpine`, set
`AGENTHUB_TEST_RLS_DOCKER=1` and run
`.venv/Scripts/python.exe -m pytest tests/integration/test_workspace_rls.py tests/unit/test_workspace_rls_composition.py`.
The integration fixture publishes a random loopback port, overrides the
migration URL and removes the disposable container on exit.
