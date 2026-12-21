# PLAT-05 workspace isolation on PostgreSQL

Revision `0091_workspace_rls` follows `0090_mcp_context_policy`. The default
migration installs dormant policies. Runtime enforcement is opt-in. Plan a
drained cutover because old processes may lose access as soon as RLS is active.

## Scope and trust

The protected tables are `agent_runs`, `approvals`, `documents`,
`workspace_memories` and the 34 `evaluation_*` tables listed in 0091.
Continue application filters and permission checks everywhere. Other tables,
checkpoint data, vector indexes and object storage need their own access controls.
The custom setting protects against missing SQL predicates. A client allowed
to run arbitrary SQL can change its own setting. Protect the broker and DSNs.

FastAPI resolves existing principal and membership dependencies first. The
shared authorization transaction is rebound immediately. Streams and new
sessions inherit the verified workspace. Each top-level transaction uses
parameterized `set_config('app.workspace_id', ..., true)`. Without scope the
workspace role sees no protected rows and cannot insert them.

Worker tasks resolve durable ownership through fixed ID lookups. A supplied
workspace must match the result. Resume also verifies the approval/run pair.
The task's existing RBAC and lease checks still apply. Retention and vector GC
require operator opt-in and a persisted workspace. Only the explicit maintenance
list in `apps/worker/workspace_rls.py` receives cross-workspace access, covering
reconciliation, approval notifications and judge drift. Register new job kinds
there before rollout. Unknown tasks, absent ownership and failed queries stop
execution. Never pass a raw message UUID as trusted scope.

## Provisioning

Use a separate deployment owner for Alembic and checkpoint setup. Have the DBA
provision three distinct logins using the secret manager. Use NOSUPERUSER,
NOBYPASSRLS, NOCREATEROLE, NOCREATEDB and NOREPLICATION. Grant no ownership,
role switching, TRUNCATE, schema creation or cross-role memberships. Restrict
PUBLIC privileges and keep search_path on trusted schemas. Allow CONNECT and
schema USAGE as needed. Neither migration nor application creates logins.

* `agenthub_workspace` needs ordinary application DML, including authorization,
  audit inserts and SELECT on audit_logs.created_at for RETURNING. Include the
  checkpoint adapter's runtime grants. Keep DDL with the deployment owner.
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

## Cutover

1. Rehearse on a disposable database. With runtime opt-in off, use the owner
   DSN for `alembic upgrade 0091_workspace_rls`. Confirm the staged policies
   and existing grants. The revision rejects pre-existing RLS on target tables.
2. Drain API requests, streams and worker jobs. Pause producers and beat.
   Activate from the repository root in the deployment environment using the
   owner URL, with `AGENTHUB_WORKSPACE_RLS_ENABLED=false` for that process.
   For a first upgrade directly from 0090, the equivalent one-step command is
   `alembic -x workspace_rls=enable upgrade 0091_workspace_rls`. Repeating an
   already-applied upgrade does not activate staged policies. Use this helper
   for the staged case, with a trusted search path and 0091 already installed.

```python
from importlib import import_module
from sqlalchemy import create_engine
from packages.core.config.settings import get_settings

revision = import_module("migrations.versions.0091_workspace_rls")
engine = create_engine(get_settings().database_sync_url)
try:
    with engine.begin() as connection:
        revision.set_enforcement(connection, enabled=True)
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
   Production transactions validate the login, ENABLE/FORCE and restrictive
   guard presence. This is a catalog check, not a proof of policy expressions.
   Review the actual predicates after any DBA changes.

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
