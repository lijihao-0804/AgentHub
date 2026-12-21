# Evaluation case origin index (0097)

Revision `0097_eval_case_agent_run` adds a nonunique PostgreSQL B-tree on
`evaluation_experiment_case_results (workspace_id, agent_run_id)` for rows
where `agent_run_id IS NOT NULL`. The lookup and online exclusions compare
both columns for equality. Multiple case links remain visible to the
ambiguity check. No data rewrite or application setting change is required.

## Maintenance window

The migration uses transactional CREATE INDEX. It waits for existing writers
and blocks writes on the case table while building. Queued locks can prolong
the interruption. A normal DROP INDEX on rollback can also block reads.
Schedule both operations with the deployment owner. Drain evaluation writers,
check long transactions, and allow space for index storage, sorting and WAL.
Set session lock and statement timeouts appropriate to the maintenance window.
If writes cannot pause, defer this migration and plan a separately reviewed
concurrent build procedure. Do not precreate the named index or stamp the revision.

Verify the target database and revision before running any deployment command.
From exactly 0096, in the approved window, use the normal deployment account.

```sh
python -m alembic current
python -m alembic upgrade 0097_eval_case_agent_run
python -m alembic current
```

Inspect the application schema and confirm a valid, ready, nonunique partial
index with the expected key order and predicate.

```sql
SELECT i.indisvalid, i.indisready, i.indisunique, pg_get_indexdef(i.indexrelid)
FROM pg_index i
WHERE i.indrelid = 'evaluation_experiment_case_results'::regclass
  AND i.indexrelid = to_regclass('ix_evaluation_case_results_workspace_agent_run');
```

On timeout, check the revision, catalog and blockers before rescheduling.
To remove only this index from exactly 0097, use
`python -m alembic downgrade 0096_metrics_update_guard` in a maintenance
window. Verify 0096 and an empty catalog result. This restores the earlier
lookup cost. For later releases follow the current rollback procedure.

## Local verification

With the cached postgres:16-alpine image and a local Docker socket, set
`ORIGIN_INDEX_LOCAL_PG=1` in the test process and run
`python -m pytest -o addopts= -qs tests/integration/test_eval_origin_index.py`.
The test migrates a fresh database and uses session-local LIKE copies of
the migrated case table with 100,000 rows. It checks actual lookup and
eligibility predicates, duplicate links, rollback and lock timeout.
It does not measure production build time, concurrent write overhead or RLS.
