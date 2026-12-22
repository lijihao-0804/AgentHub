"""Durable voice reservations and a tenant-free UTC daily counter."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0105_voice_turns"
down_revision = "0104_coach_view"
branch_labels = None
depends_on = None
TABLE = "voice_turns"


def upgrade() -> None:
    op.create_table(
        "voice_daily_totals",
        sa.Column("budget_day", sa.Date(), nullable=False),
        sa.Column("charged_cny", sa.Numeric(precision=28, scale=10), nullable=False),
        sa.CheckConstraint("charged_cny >= 0", name="ck_voice_total_nonnegative"),
        sa.PrimaryKeyConstraint("budget_day"),
    )
    op.create_table(
        TABLE,
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("workspace_id", sa.Uuid(), nullable=False),
        sa.Column("subject_id", sa.Uuid(), nullable=False),
        sa.Column("conversation_id", sa.Uuid(), nullable=False),
        sa.Column("thread_id", sa.Uuid(), nullable=False),
        sa.Column("agent_version_id", sa.Uuid(), nullable=False),
        sa.Column("request_key_hash", sa.String(length=64), nullable=False),
        sa.Column("profile_hash", sa.String(length=64), nullable=False),
        sa.Column("budget_day", sa.Date(), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("reserved_cny", sa.Numeric(precision=24, scale=10), nullable=False),
        sa.Column("estimated_cny", sa.Numeric(precision=24, scale=10), nullable=True),
        sa.Column("charged_cny", sa.Numeric(precision=24, scale=10), nullable=False),
        sa.Column("metrics", postgresql.JSONB(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint(
            "(status = 'RESERVED' AND finished_at IS NULL) OR "
            "(status IN ('SUCCEEDED','FAILED','CANCELLED','UNKNOWN_OUTCOME') "
            "AND finished_at IS NOT NULL)",
            name="ck_voice_state",
        ),
        sa.CheckConstraint(
            "reserved_cny > 0 AND charged_cny >= 0 AND estimated_cny >= 0", name="ck_voice_amounts"
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id", "agent_version_id"],
            ["agent_versions.workspace_id", "agent_versions.id"],
            name="fk_voice_version",
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "workspace_id", "subject_id", "request_key_hash", name="uq_voice_request"
        ),
    )
    op.create_index(
        "ix_voice_subject_day",
        "voice_turns",
        ["workspace_id", "subject_id", "budget_day"],
        unique=False,
    )
    op.create_index(
        "ix_voice_version_created",
        "voice_turns",
        ["workspace_id", "agent_version_id", "created_at"],
        unique=False,
    )
    op.create_index(
        "uq_voice_active",
        "voice_turns",
        ["workspace_id", "subject_id"],
        unique=True,
        postgresql_where=sa.text("status = 'RESERVED'"),
    )

    # Follow 0091 even on installations that enabled enforcement before 0102.
    predicate = """
        current_user IN ('agenthub_control', 'agenthub_worker')
        OR (current_user = 'agenthub_workspace'
            AND workspace_id = CAST(NULLIF(current_setting('app.workspace_id', true), '') AS uuid))
    """
    op.execute("""
        CREATE POLICY ah_access ON voice_turns FOR ALL
        USING (current_user IN ('agenthub_workspace', 'agenthub_worker', 'agenthub_control'))
    """)
    op.execute(f"""
        CREATE POLICY ah_workspace ON voice_turns AS RESTRICTIVE FOR ALL
        USING ({predicate}) WITH CHECK ({predicate})
    """)
    op.execute("""
        DO $$ DECLARE parent pg_class%ROWTYPE;
        BEGIN
            SELECT * INTO STRICT parent FROM pg_class WHERE oid = 'agent_runs'::regclass;
            IF parent.relrowsecurity THEN
                ALTER TABLE voice_turns ENABLE ROW LEVEL SECURITY;
            END IF;
            IF parent.relforcerowsecurity THEN
                ALTER TABLE voice_turns FORCE ROW LEVEL SECURITY;
            END IF;
        END $$;
    """)


def downgrade() -> None:
    op.drop_table("voice_turns")
    op.drop_table("voice_daily_totals")
