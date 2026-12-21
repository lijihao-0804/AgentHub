"""Persist one blind review per evaluation run."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "0098_eval_run_blind_reviews"
down_revision = "0097_eval_case_agent_run"
branch_labels = None
depends_on = None

TABLE = "evaluation_run_blind_reviews"


def upgrade() -> None:
    op.create_table(
        TABLE,
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("workspace_id", sa.Uuid(), nullable=False),
        sa.Column("experiment_run_id", sa.Uuid(), nullable=False),
        sa.Column("submitter_id", sa.Uuid(), nullable=False),
        sa.Column("reviewer_a_id", sa.Uuid(), nullable=False),
        sa.Column("reviewer_b_id", sa.Uuid(), nullable=False),
        sa.Column("adjudicator_id", sa.Uuid(), nullable=False),
        sa.Column("nonce", sa.Uuid(), nullable=False),
        sa.Column("plan_hash", sa.String(64), nullable=False),
        sa.Column("status", sa.String(24), nullable=False, server_default="REVIEWING"),
        sa.Column("reviews", JSONB(), nullable=False, server_default=sa.text("'{}'::jsonb")),
        sa.Column("adjudication", JSONB(none_as_null=True)),
        sa.Column("summary", JSONB(none_as_null=True)),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.Column("completed_at", sa.DateTime(timezone=True)),
        sa.ForeignKeyConstraint(
            ["workspace_id", "experiment_run_id"],
            ["evaluation_experiment_runs.workspace_id", "evaluation_experiment_runs.id"],
            name="fk_eval_blind_reviews_run_workspace",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["submitter_id"],
            ["users.id"],
            name="fk_eval_blind_reviews_submitter",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["reviewer_a_id"],
            ["users.id"],
            name="fk_eval_blind_reviews_reviewer_a",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["reviewer_b_id"],
            ["users.id"],
            name="fk_eval_blind_reviews_reviewer_b",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["adjudicator_id"],
            ["users.id"],
            name="fk_eval_blind_reviews_adjudicator",
            ondelete="RESTRICT",
        ),
        sa.UniqueConstraint("workspace_id", "experiment_run_id", name="uq_eval_blind_reviews_run"),
        sa.CheckConstraint(
            "status IN ('REVIEWING', 'ADJUDICATING', 'COMPLETED')",
            name="ck_eval_blind_reviews_status",
        ),
        sa.CheckConstraint(
            "submitter_id <> reviewer_a_id AND submitter_id <> reviewer_b_id "
            "AND submitter_id <> adjudicator_id AND reviewer_a_id <> reviewer_b_id "
            "AND reviewer_a_id <> adjudicator_id AND reviewer_b_id <> adjudicator_id",
            name="ck_eval_blind_reviews_distinct_people",
        ),
    )

    # Match 0091 even when enforcement was enabled before this upgrade.
    predicate = """
        current_user IN ('agenthub_control', 'agenthub_worker')
        OR (current_user = 'agenthub_workspace'
            AND workspace_id = CAST(NULLIF(current_setting('app.workspace_id', true), '') AS uuid))
    """
    op.execute(f"""
        CREATE POLICY ah_access ON {TABLE} FOR ALL
        USING (current_user IN ('agenthub_workspace', 'agenthub_worker', 'agenthub_control'))
    """)
    op.execute(f"""
        CREATE POLICY ah_workspace ON {TABLE} AS RESTRICTIVE FOR ALL
        USING ({predicate}) WITH CHECK ({predicate})
    """)
    op.execute(f"""
        DO $$ DECLARE parent pg_class%ROWTYPE;
        BEGIN
            SELECT * INTO STRICT parent FROM pg_class
            WHERE oid = 'evaluation_experiment_runs'::regclass;
            IF parent.relrowsecurity THEN
                ALTER TABLE {TABLE} ENABLE ROW LEVEL SECURITY;
            END IF;
            IF parent.relforcerowsecurity THEN
                ALTER TABLE {TABLE} FORCE ROW LEVEL SECURITY;
            END IF;
        END $$;
    """)


def downgrade() -> None:
    op.drop_table(TABLE)
