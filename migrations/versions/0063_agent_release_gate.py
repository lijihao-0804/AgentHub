"""Separate an agent's published versions from its gated active version."""

import sqlalchemy as sa
from alembic import op

revision = "0063_agent_release_gate"
down_revision = "0062_prefix_regression_category"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_unique_constraint(
        "uq_agent_versions_agent_id", "agent_versions", ["workspace_id", "agent_id", "id"]
    )
    op.add_column("agents", sa.Column("active_version_id", sa.Uuid()))
    op.add_column("agents", sa.Column("release_gate_policy_id", sa.Uuid()))
    op.create_foreign_key(
        "fk_agents_active_release_version",
        "agents",
        "agent_versions",
        ["workspace_id", "id", "active_version_id"],
        ["workspace_id", "agent_id", "id"],
    )
    op.create_foreign_key(
        "fk_agents_release_gate_policy",
        "agents",
        "evaluation_release_gate_policies",
        ["workspace_id", "release_gate_policy_id"],
        ["workspace_id", "id"],
        ondelete="RESTRICT",
    )
    op.create_check_constraint(
        "ck_agents_release_binding_pair",
        "agents",
        "(active_version_id IS NULL) = (release_gate_policy_id IS NULL)",
    )
    op.add_column("thread_turns", sa.Column("agent_version_id", sa.Uuid()))
    op.create_foreign_key(
        "fk_thread_turns_agent_version_workspace",
        "thread_turns",
        "agent_versions",
        ["workspace_id", "agent_version_id"],
        ["workspace_id", "id"],
        ondelete="RESTRICT",
    )
    op.create_table(
        "agent_release_transitions",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("workspace_id", sa.Uuid(), nullable=False),
        sa.Column("agent_id", sa.Uuid(), nullable=False),
        sa.Column("operation_id", sa.Uuid(), nullable=False),
        sa.Column("sequence", sa.Integer(), nullable=False),
        sa.Column("kind", sa.String(16), nullable=False),
        sa.Column("from_version_id", sa.Uuid(), nullable=False),
        sa.Column("to_version_id", sa.Uuid(), nullable=False),
        sa.Column("gate_decision_id", sa.Uuid()),
        sa.Column("actor_user_id", sa.Uuid(), nullable=False),
        sa.Column("reason", sa.String(1000), nullable=False),
        sa.Column("request_hash", sa.String(64), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id", "agent_id"],
            ["agents.workspace_id", "agents.id"],
            name="fk_agent_release_transitions_agent",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id", "agent_id", "from_version_id"],
            ["agent_versions.workspace_id", "agent_versions.agent_id", "agent_versions.id"],
            name="fk_agent_release_transitions_from_version",
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id", "agent_id", "to_version_id"],
            ["agent_versions.workspace_id", "agent_versions.agent_id", "agent_versions.id"],
            name="fk_agent_release_transitions_to_version",
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id", "gate_decision_id"],
            [
                "evaluation_release_gate_decisions.workspace_id",
                "evaluation_release_gate_decisions.id",
            ],
            name="fk_agent_release_transitions_decision",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["actor_user_id"],
            ["users.id"],
            name="fk_agent_release_transitions_actor",
            ondelete="RESTRICT",
        ),
        sa.CheckConstraint(
            "(kind = 'ACTIVATE' AND gate_decision_id IS NOT NULL) OR "
            "(kind = 'ROLLBACK' AND gate_decision_id IS NULL)",
            name="ck_agent_release_transition_kind",
        ),
        sa.CheckConstraint(
            "from_version_id <> to_version_id AND sequence > 0",
            name="ck_agent_release_transition_order",
        ),
        sa.UniqueConstraint("agent_id", "operation_id", name="uq_agent_release_operation"),
        sa.UniqueConstraint("agent_id", "sequence", name="uq_agent_release_sequence"),
    )


def downgrade() -> None:
    op.drop_table("agent_release_transitions")
    op.drop_constraint(
        "fk_thread_turns_agent_version_workspace", "thread_turns", type_="foreignkey"
    )
    op.drop_column("thread_turns", "agent_version_id")
    op.drop_constraint("ck_agents_release_binding_pair", "agents", type_="check")
    op.drop_constraint("fk_agents_release_gate_policy", "agents", type_="foreignkey")
    op.drop_constraint("fk_agents_active_release_version", "agents", type_="foreignkey")
    op.drop_column("agents", "release_gate_policy_id")
    op.drop_column("agents", "active_version_id")
    op.drop_constraint("uq_agent_versions_agent_id", "agent_versions", type_="unique")
