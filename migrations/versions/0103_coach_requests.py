"""Reserve Coach request digests without storing transient context."""

import sqlalchemy as sa
from alembic import op

revision = "0103_coach_requests"
down_revision = "0102_coach_bindings"
branch_labels = None
depends_on = None

TABLE = "coach_requests"


def upgrade() -> None:
    op.create_table(
        TABLE,
        sa.Column("workspace_id", sa.Uuid(), primary_key=True),
        sa.Column("thread_id", sa.Uuid(), primary_key=True),
        sa.Column("client_token", sa.String(32), primary_key=True),
        sa.Column("digest", sa.String(64), nullable=False),
        sa.ForeignKeyConstraint(
            ["workspace_id", "thread_id"],
            ["agent_threads.workspace_id", "agent_threads.id"],
            name="fk_coach_requests_thread_workspace",
            ondelete="CASCADE",
        ),
        sa.CheckConstraint(
            "client_token ~ '^[0-9a-f]{32}$'", name="ck_coach_requests_client_token"
        ),
        sa.CheckConstraint("digest ~ '^[0-9a-f]{64}$'", name="ck_coach_requests_digest"),
    )
    if op.get_bind().dialect.name != "postgresql":
        return

    predicate = """
        current_user IN ('agenthub_control', 'agenthub_worker')
        OR (current_user = 'agenthub_workspace'
            AND workspace_id = CAST(NULLIF(current_setting('app.workspace_id', true), '') AS uuid))
    """
    op.execute("""
        CREATE POLICY ah_access ON coach_requests FOR ALL
        USING (current_user IN ('agenthub_workspace', 'agenthub_worker', 'agenthub_control'))
    """)
    op.execute(f"""
        CREATE POLICY ah_workspace ON coach_requests AS RESTRICTIVE FOR ALL
        USING ({predicate}) WITH CHECK ({predicate})
    """)
    op.execute("""
        DO $$ DECLARE parent pg_class%ROWTYPE;
        BEGIN
            SELECT * INTO STRICT parent FROM pg_class WHERE oid = 'coach_bindings'::regclass;
            IF parent.relrowsecurity THEN
                ALTER TABLE coach_requests ENABLE ROW LEVEL SECURITY;
            END IF;
            IF parent.relforcerowsecurity THEN
                ALTER TABLE coach_requests FORCE ROW LEVEL SECURITY;
            END IF;
        END $$;
    """)


def downgrade() -> None:
    op.drop_table(TABLE)
