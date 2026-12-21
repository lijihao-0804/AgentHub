"""Avoid invalidating a closed hour on an unchanged metrics projection."""

from alembic import op

revision = "0096_metrics_update_guard"
down_revision = "0095_online_policy_publication"
branch_labels = None
depends_on = None

# Frozen 0094 projection. Generate both sides and UPDATE OF from the same list.
_COLUMNS = (
    "workspace_id",
    "started_at",
    "agent_version_id",
    "status",
    "completed_at",
    "failure_code",
    "model_step_count",
    "total_tokens",
    "total_input_tokens",
    "total_output_tokens",
    "total_cached_tokens",
    "total_cost_amount",
    "cost_currency",
    "cost_is_estimate",
)


def upgrade() -> None:
    if op.get_bind().dialect.name != "postgresql":
        return
    # PostgreSQL checks AFTER ... WHEN before queuing a row event. Keep the
    # original invoker, search path, shared locks and OLD/NEW invalidation.
    op.execute("""
        CREATE OR REPLACE TRIGGER invalidate_run_metrics_hourly
        AFTER INSERT OR DELETE ON agent_runs
        FOR EACH ROW EXECUTE FUNCTION invalidate_run_metrics_hourly()
    """)
    changed = " OR ".join(f"OLD.{c} IS DISTINCT FROM NEW.{c}" for c in _COLUMNS)
    op.execute(f"""
        CREATE TRIGGER invalidate_run_metrics_hourly_update
        AFTER UPDATE OF {", ".join(_COLUMNS)} ON agent_runs
        FOR EACH ROW WHEN ({changed})
        EXECUTE FUNCTION invalidate_run_metrics_hourly()
    """)


def downgrade() -> None:
    if op.get_bind().dialect.name != "postgresql":
        return
    op.execute("DROP TRIGGER invalidate_run_metrics_hourly_update ON agent_runs")
    op.execute(f"""
        CREATE OR REPLACE TRIGGER invalidate_run_metrics_hourly
        AFTER INSERT OR DELETE OR UPDATE OF {", ".join(_COLUMNS)}
        ON agent_runs FOR EACH ROW EXECUTE FUNCTION invalidate_run_metrics_hourly()
    """)
