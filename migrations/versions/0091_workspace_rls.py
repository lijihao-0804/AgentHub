"""Stage workspace policies without altering access until explicit activation.

Provision separate agenthub_workspace, agenthub_control and agenthub_worker
logins with ordinary DML grants only (no ownership, role switching, TRUNCATE,
superuser or BYPASSRLS). Only the latter two are trusted for unscoped work.
Run alembic -x workspace_rls=enable upgrade head on initial installation,
or call set_enforcement(connection, enabled=True) in an owner transaction
after staging. Use enabled=False to roll back enforcement before reverting
application hooks. No roles, credentials or grants are managed by Alembic.
"""

import sqlalchemy as sa
from alembic import context, op

revision = "0091_workspace_rls"
down_revision = "0090_mcp_context_policy"
branch_labels = None
depends_on = None

TABLES = (
    "agent_runs",
    "approvals",
    "documents",
    "workspace_memories",
    "evaluation_ablation_results",
    "evaluation_dataset_items",
    "evaluation_dataset_versions",
    "evaluation_datasets",
    "evaluation_dispatch_decisions",
    "evaluation_dispatch_permits",
    "evaluation_environment_profiles",
    "evaluation_evidence_assessments",
    "evaluation_evidence_records",
    "evaluation_execution_policies",
    "evaluation_execution_policy_revocations",
    "evaluation_execution_policy_versions",
    "evaluation_experiment_case_results",
    "evaluation_experiment_comparisons",
    "evaluation_experiment_holdout_exposures",
    "evaluation_experiment_runs",
    "evaluation_experiment_variants",
    "evaluation_experiments",
    "evaluation_holdout_answer_grants",
    "evaluation_holdout_budgets",
    "evaluation_interactive_episode_turns",
    "evaluation_interactive_episodes",
    "evaluation_judge_calibration_runs",
    "evaluation_metric_results",
    "evaluation_metric_snapshots",
    "evaluation_online_policies",
    "evaluation_online_samples",
    "evaluation_profile_versions",
    "evaluation_profiles",
    "evaluation_release_gate_decisions",
    "evaluation_release_gate_policies",
    "evaluation_rubric_versions",
    "evaluation_run_bindings",
    "evaluation_scoring_runs",
)

# Exact effective roles avoid implicit privileges through group membership.
# Empty custom GUCs survive SET LOCAL on reused PostgreSQL connections.
PREDICATE = """
    current_user IN ('agenthub_control', 'agenthub_worker')
    OR (current_user = 'agenthub_workspace'
        AND workspace_id = CAST(NULLIF(current_setting('app.workspace_id', true), '') AS uuid))
"""


def set_enforcement(connection: sa.Connection, *, enabled: bool) -> None:
    for table in TABLES:
        for action in ("ENABLE", "FORCE") if enabled else ("NO FORCE", "DISABLE"):
            connection.execute(sa.text(f"ALTER TABLE {table} {action} ROW LEVEL SECURITY"))


def upgrade() -> None:
    connection = op.get_bind()
    if connection.dialect.name != "postgresql":
        return
    mode = context.get_x_argument(as_dictionary=True).get("workspace_rls", "stage")
    if mode not in ("stage", "enable"):
        raise ValueError("workspace_rls must be stage or enable")
    for table in TABLES:
        # Refuse to take ownership of any existing RLS configuration.
        op.execute(f"""
            DO $$ BEGIN
                IF EXISTS (SELECT FROM pg_class WHERE oid = '{table}'::regclass
                           AND (relrowsecurity OR relforcerowsecurity))
                   OR EXISTS (SELECT FROM pg_policy WHERE polrelid = '{table}'::regclass)
                THEN RAISE EXCEPTION 'Existing RLS configuration on {table}';
                END IF;
            END $$""")
        # Restrictive guard remains effective even if a permissive policy is added.
        op.execute(f"""
            CREATE POLICY ah_access ON {table} FOR ALL
            USING (current_user IN ('agenthub_workspace', 'agenthub_worker', 'agenthub_control'))
        """)
        op.execute(f"""
            CREATE POLICY ah_workspace ON {table} AS RESTRICTIVE FOR ALL
            USING ({PREDICATE}) WITH CHECK ({PREDICATE})""")
    if mode == "enable":
        set_enforcement(connection, enabled=True)


def downgrade() -> None:
    connection = op.get_bind()
    if connection.dialect.name != "postgresql":
        return
    set_enforcement(connection, enabled=False)
    for table in TABLES:
        op.execute(f"DROP POLICY ah_access ON {table}")
        op.execute(f"DROP POLICY ah_workspace ON {table}")
