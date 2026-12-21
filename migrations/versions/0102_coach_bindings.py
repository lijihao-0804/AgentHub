"""Reserve site conversations before creating their threads."""

import sqlalchemy as sa
from alembic import op

revision = "0102_coach_bindings"
down_revision = "0101_run_evaluation_origin"
branch_labels = None
depends_on = None

TABLE = "coach_bindings"


def upgrade() -> None:
    op.create_table(
        TABLE,
        sa.Column("workspace_id", sa.Uuid(), primary_key=True),
        sa.Column("conversation_id", sa.Uuid(), primary_key=True),
        sa.Column("subject_id", sa.Uuid(), nullable=False),
        sa.Column("agent_id", sa.Uuid(), nullable=False),
        sa.Column("actor_id", sa.Uuid(), nullable=False),
        # No thread FK: the binding reserves the ID before the thread exists.
        sa.Column("thread_id", sa.Uuid(), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(
            ["workspace_id", "agent_id"],
            ["agents.workspace_id", "agents.id"],
            name="fk_coach_bindings_agent_workspace",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["actor_id"], ["users.id"], name="fk_coach_bindings_actor", ondelete="RESTRICT"
        ),
        sa.UniqueConstraint("thread_id", name="uq_coach_bindings_thread_id"),
    )
    op.create_index("ix_coach_bindings_workspace_subject", TABLE, ["workspace_id", "subject_id"])
    op.create_index("ix_coach_bindings_workspace_agent", TABLE, ["workspace_id", "agent_id"])

    if op.get_bind().dialect.name != "postgresql":
        return

    # Follow 0091 even on installations that enabled enforcement before 0102.
    predicate = """
        current_user IN ('agenthub_control', 'agenthub_worker')
        OR (current_user = 'agenthub_workspace'
            AND workspace_id = CAST(NULLIF(current_setting('app.workspace_id', true), '') AS uuid))
    """
    op.execute("""
        CREATE POLICY ah_access ON coach_bindings FOR ALL
        USING (current_user IN ('agenthub_workspace', 'agenthub_worker', 'agenthub_control'))
    """)
    op.execute(f"""
        CREATE POLICY ah_workspace ON coach_bindings AS RESTRICTIVE FOR ALL
        USING ({predicate}) WITH CHECK ({predicate})
    """)
    op.execute("""
        DO $$ DECLARE parent pg_class%ROWTYPE;
        BEGIN
            SELECT * INTO STRICT parent FROM pg_class WHERE oid = 'agent_runs'::regclass;
            IF parent.relrowsecurity THEN
                ALTER TABLE coach_bindings ENABLE ROW LEVEL SECURITY;
            END IF;
            IF parent.relforcerowsecurity THEN
                ALTER TABLE coach_bindings FORCE ROW LEVEL SECURITY;
            END IF;
        END $$;
    """)


def downgrade() -> None:
    op.drop_table(TABLE)
