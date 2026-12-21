"""Expired execution scan and transactional cold storage for Run history."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "0087_run_retention"
down_revision = "0086_memory_governance"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_index(
        "ix_agent_runs_expired_lease",
        "agent_runs",
        ["execution_lease_expires_at", "id"],
        # Usable even with a generic prepared plan for the status IN list.
        postgresql_where=sa.text("execution_owner IS NOT NULL"),
    )
    op.create_index(
        "ix_agent_runs_retention",
        "agent_runs",
        ["workspace_id", "completed_at", "id"],
        postgresql_where=sa.text("status IN ('SUCCEEDED', 'FAILED', 'CANCELLED')"),
    )
    op.create_table(
        "agent_run_retention_archives",
        sa.Column("id", sa.BigInteger(), sa.Identity(), primary_key=True),
        sa.Column("workspace_id", sa.Uuid(), nullable=False),
        sa.Column("run_id", sa.Uuid(), nullable=False),
        sa.Column("source_table", sa.String(32), nullable=False),
        sa.Column("payload", JSONB(), nullable=False),
        sa.Column(
            "archived_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
    )
    op.create_index(
        "ix_run_archive_workspace_run", "agent_run_retention_archives", ["workspace_id", "run_id"]
    )


def downgrade() -> None:
    # Never discard the only retained copy of a Run's history.
    op.execute("LOCK TABLE agent_run_retention_archives IN ACCESS EXCLUSIVE MODE")
    if op.get_bind().scalar(sa.text("SELECT EXISTS (SELECT FROM agent_run_retention_archives)")):
        raise RuntimeError("Restore archived Run history before downgrading")
    op.drop_table("agent_run_retention_archives")
    op.drop_index("ix_agent_runs_retention", table_name="agent_runs")
    op.drop_index("ix_agent_runs_expired_lease", table_name="agent_runs")
