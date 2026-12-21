"""PLAT-07. UTC hourly Run statistics and transactional invalidation."""

from alembic import op

revision = "0094_run_metrics_hourly"
down_revision = "0093_run_subtasks"
branch_labels = None
depends_on = None


def upgrade() -> None:
    if op.get_bind().dialect.name != "postgresql":
        return
    # NULL agent_version_id is reserved for the empty-hour coverage row.
    op.execute("""
        CREATE TABLE run_metrics_hourly (
            workspace_id uuid NOT NULL REFERENCES workspaces(id) ON DELETE CASCADE,
            hour_start timestamptz NOT NULL,
            agent_version_id uuid,
            currency varchar(3),
            failure_code text,
            runs bigint NOT NULL,
            succeeded bigint NOT NULL, failed bigint NOT NULL,
            cancelled bigint NOT NULL, needs_attention bigint NOT NULL,
            durations numeric[],
            tokens bigint, token_count bigint NOT NULL,
            input_tokens bigint, input_count bigint NOT NULL,
            output_tokens bigint, output_count bigint NOT NULL,
            cached_tokens bigint, cached_count bigint NOT NULL,
            cache_hits bigint, cache_prompt bigint, cache_samples bigint NOT NULL,
            cost numeric, cost_count bigint NOT NULL,
            successful_cost numeric, successful_cost_count bigint NOT NULL,
            estimated_count bigint NOT NULL, exact_count bigint NOT NULL,
            CHECK ((runs = 0) = (agent_version_id IS NULL))
        )
    """)
    op.execute("""
        CREATE UNIQUE INDEX ix_run_metrics_hourly_workspace_hour
        ON run_metrics_hourly (workspace_id, hour_start, agent_version_id, currency, failure_code)
        NULLS NOT DISTINCT
    """)
    # Follow 0091 activation and rollback without changing that frozen migration.
    op.execute("ALTER TABLE run_metrics_hourly ENABLE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE run_metrics_hourly FORCE ROW LEVEL SECURITY")
    op.execute("""
        CREATE POLICY hourly_scope ON run_metrics_hourly USING (
            NOT row_security_active('agent_runs'::regclass)
            OR current_user IN ('agenthub_control','agenthub_worker')
            OR (current_user = 'agenthub_workspace' AND workspace_id =
                CAST(NULLIF(current_setting('app.workspace_id', true), '') AS uuid))
        )
    """)
    # Shared writer locks coexist. A builder takes a nonblocking exclusive
    # lock before reading the hour, including when it was previously empty.
    op.execute("""
        CREATE FUNCTION invalidate_run_metrics_hourly() RETURNS trigger
        LANGUAGE plpgsql SET search_path FROM CURRENT AS $$
        DECLARE
            w uuid;
            h timestamptz;
        BEGIN
            IF TG_OP <> 'INSERT' THEN
                w := OLD.workspace_id;
                h := date_trunc('hour', OLD.started_at, 'UTC');
                PERFORM pg_advisory_xact_lock_shared(hashtext(w::text),
                    CAST(extract(epoch FROM h)/3600 AS integer));
                DELETE FROM run_metrics_hourly WHERE workspace_id=w AND hour_start=h;
            END IF;
            IF TG_OP <> 'DELETE' AND (TG_OP='INSERT' OR
                (w,h) IS DISTINCT FROM (NEW.workspace_id,date_trunc('hour',NEW.started_at,'UTC')))
            THEN
                w := NEW.workspace_id;
                h := date_trunc('hour', NEW.started_at, 'UTC');
                PERFORM pg_advisory_xact_lock_shared(hashtext(w::text),
                    CAST(extract(epoch FROM h)/3600 AS integer));
                DELETE FROM run_metrics_hourly WHERE workspace_id=w AND hour_start=h;
            END IF;
            RETURN NULL;
        END $$
    """)
    op.execute("""
        CREATE TRIGGER invalidate_run_metrics_hourly
        AFTER INSERT OR DELETE OR UPDATE OF workspace_id, started_at, agent_version_id,
            status, completed_at, failure_code, model_step_count, total_tokens,
            total_input_tokens, total_output_tokens, total_cached_tokens,
            total_cost_amount, cost_currency, cost_is_estimate
        ON agent_runs FOR EACH ROW EXECUTE FUNCTION invalidate_run_metrics_hourly()
    """)


def downgrade() -> None:
    if op.get_bind().dialect.name != "postgresql":
        return
    op.execute("DROP TRIGGER invalidate_run_metrics_hourly ON agent_runs")
    op.execute("DROP FUNCTION invalidate_run_metrics_hourly()")
    op.drop_table("run_metrics_hourly")
