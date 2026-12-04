"""V2-1a evaluation execution policy tables (D01 PEP persistence)."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0070_evaluation_execution_policy"
down_revision = "0069_release_gate_method_version"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "evaluation_execution_policies",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("workspace_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("name", sa.String(length=200), nullable=False),
        sa.Column("description", sa.Text(), nullable=True),
        sa.Column("created_by", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id"],
            ["workspaces.id"],
            name="fk_eval_exec_policies_workspace",
            ondelete="CASCADE",
        ),
        sa.UniqueConstraint("workspace_id", "id", name="uq_eval_exec_policies_workspace_id"),
        sa.UniqueConstraint("workspace_id", "name", name="uq_eval_exec_policies_name"),
    )
    op.create_table(
        "evaluation_execution_policy_versions",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("workspace_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("policy_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("mode", sa.String(length=24), nullable=False),
        sa.Column(
            "tool_rules", postgresql.JSONB(), nullable=False, server_default=sa.text("'{}'::jsonb")
        ),
        sa.Column(
            "allowed_resource_scopes",
            postgresql.JSONB(),
            nullable=False,
            server_default=sa.text("'[]'::jsonb"),
        ),
        sa.Column(
            "allowed_connection_ids",
            postgresql.JSONB(),
            nullable=False,
            server_default=sa.text("'[]'::jsonb"),
        ),
        sa.Column(
            "effect_allowlist",
            postgresql.JSONB(),
            nullable=False,
            server_default=sa.text("'[]'::jsonb"),
        ),
        sa.Column("network_policy_ref", sa.String(length=200), nullable=True),
        sa.Column("environment_profile_ref", sa.String(length=200), nullable=True),
        sa.Column(
            "limits", postgresql.JSONB(), nullable=False, server_default=sa.text("'{}'::jsonb")
        ),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("policy_hash", sa.String(length=64), nullable=False),
        sa.Column("created_by", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column("published_at", sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(
            ["workspace_id", "policy_id"],
            ["evaluation_execution_policies.workspace_id", "evaluation_execution_policies.id"],
            name="fk_eval_exec_policy_versions_policy",
            ondelete="CASCADE",
        ),
        sa.CheckConstraint(
            "mode IN ('READ_ONLY','SANDBOX','MOCK','REPLAY','LIVE')",
            name="ck_eval_exec_policy_versions_mode",
        ),
        sa.CheckConstraint(
            "status IN ('DRAFT','PUBLISHED')", name="ck_eval_exec_policy_versions_status"
        ),
        sa.UniqueConstraint(
            "workspace_id", "policy_id", "revision", name="uq_eval_exec_policy_versions_rev"
        ),
        sa.UniqueConstraint("workspace_id", "id", name="uq_eval_exec_policy_versions_workspace_id"),
    )
    op.create_index(
        "ix_eval_exec_policy_versions_policy",
        "evaluation_execution_policy_versions",
        ["workspace_id", "policy_id"],
    )
    op.create_table(
        "evaluation_execution_policy_revocations",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("workspace_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("policy_version_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("reason", sa.Text(), nullable=True),
        sa.Column("revoked_by", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id", "policy_version_id"],
            [
                "evaluation_execution_policy_versions.workspace_id",
                "evaluation_execution_policy_versions.id",
            ],
            name="fk_eval_exec_policy_revocations_version",
            ondelete="CASCADE",
        ),
        sa.UniqueConstraint(
            "workspace_id", "policy_version_id", name="uq_eval_exec_policy_revocations_version"
        ),
    )
    op.create_table(
        "evaluation_run_bindings",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("workspace_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("experiment_run_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("case_result_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("agent_run_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("policy_version_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("policy_hash", sa.String(length=64), nullable=False),
        sa.Column("environment_instance_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("lease_fence", sa.BigInteger(), nullable=True),
        sa.Column("origin", sa.String(length=16), nullable=False),
        sa.Column("principal_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id", "policy_version_id"],
            [
                "evaluation_execution_policy_versions.workspace_id",
                "evaluation_execution_policy_versions.id",
            ],
            name="fk_eval_run_bindings_policy_version",
            ondelete="RESTRICT",
        ),
        sa.UniqueConstraint("workspace_id", "agent_run_id", name="uq_eval_run_bindings_agent_run"),
        sa.UniqueConstraint("workspace_id", "id", name="uq_eval_run_bindings_workspace_id"),
    )
    op.create_index(
        "ix_eval_run_bindings_experiment_run",
        "evaluation_run_bindings",
        ["workspace_id", "experiment_run_id"],
    )
    op.create_table(
        "evaluation_dispatch_decisions",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("workspace_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("run_binding_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("policy_version_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("policy_hash", sa.String(length=64), nullable=False),
        sa.Column("mode", sa.String(length=24), nullable=False),
        sa.Column("effect", sa.String(length=32), nullable=False),
        sa.Column("decision", sa.String(length=16), nullable=False),
        sa.Column("reason_code", sa.String(length=64), nullable=False),
        sa.Column("destination_scope_hash", sa.String(length=64), nullable=False),
        sa.Column("tool_revision_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("args_hash", sa.String(length=64), nullable=True),
        sa.Column("logical_action_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("lease_fence", sa.BigInteger(), nullable=True),
        sa.Column("decision_hash", sa.String(length=64), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id", "run_binding_id"],
            ["evaluation_run_bindings.workspace_id", "evaluation_run_bindings.id"],
            name="fk_eval_dispatch_decisions_binding",
            ondelete="CASCADE",
        ),
        sa.CheckConstraint(
            "decision IN ('ALLOW','DENY','MOCK','REPLAY')",
            name="ck_eval_dispatch_decisions_decision",
        ),
        sa.UniqueConstraint("workspace_id", "id", name="uq_eval_dispatch_decisions_workspace_id"),
    )
    op.create_index(
        "ix_eval_dispatch_decisions_binding",
        "evaluation_dispatch_decisions",
        ["workspace_id", "run_binding_id"],
    )
    op.create_index(
        "ix_eval_dispatch_decisions_action",
        "evaluation_dispatch_decisions",
        ["workspace_id", "logical_action_id"],
    )


def downgrade() -> None:
    op.drop_index("ix_eval_dispatch_decisions_action", table_name="evaluation_dispatch_decisions")
    op.drop_index("ix_eval_dispatch_decisions_binding", table_name="evaluation_dispatch_decisions")
    op.drop_table("evaluation_dispatch_decisions")
    op.drop_index("ix_eval_run_bindings_experiment_run", table_name="evaluation_run_bindings")
    op.drop_table("evaluation_run_bindings")
    op.drop_table("evaluation_execution_policy_revocations")
    op.drop_index(
        "ix_eval_exec_policy_versions_policy", table_name="evaluation_execution_policy_versions"
    )
    op.drop_table("evaluation_execution_policy_versions")
    op.drop_table("evaluation_execution_policies")
