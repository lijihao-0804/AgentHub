"""V2 integration closure: freeze execution policy/profile/environment/budget on experiments.

Revision id kept <= 32 chars for alembic_version.
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0080_experiment_runtime_binding"
down_revision = "0079_evaluation_env_profiles"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("evaluation_experiments", sa.Column("execution_policy_version_id", postgresql.UUID(as_uuid=True), nullable=True))
    op.add_column("evaluation_experiments", sa.Column("profile_version_id", postgresql.UUID(as_uuid=True), nullable=True))
    op.add_column("evaluation_experiments", sa.Column("environment_profile_version_id", postgresql.UUID(as_uuid=True), nullable=True))
    op.add_column("evaluation_experiments", sa.Column("budget_policy", postgresql.JSONB(), nullable=False, server_default=sa.text("'{}'::jsonb")))
    op.add_column("evaluation_experiment_runs", sa.Column("execution_policy_version_id", postgresql.UUID(as_uuid=True), nullable=True))
    op.add_column("evaluation_experiment_runs", sa.Column("profile_version_id", postgresql.UUID(as_uuid=True), nullable=True))
    op.add_column("evaluation_experiment_runs", sa.Column("environment_profile_version_id", postgresql.UUID(as_uuid=True), nullable=True))
    op.add_column("evaluation_experiment_runs", sa.Column("budget_policy", postgresql.JSONB(), nullable=False, server_default=sa.text("'{}'::jsonb")))


def downgrade() -> None:
    op.drop_column("evaluation_experiment_runs", "budget_policy")
    op.drop_column("evaluation_experiment_runs", "environment_profile_version_id")
    op.drop_column("evaluation_experiment_runs", "profile_version_id")
    op.drop_column("evaluation_experiment_runs", "execution_policy_version_id")
    op.drop_column("evaluation_experiments", "budget_policy")
    op.drop_column("evaluation_experiments", "environment_profile_version_id")
    op.drop_column("evaluation_experiments", "profile_version_id")
    op.drop_column("evaluation_experiments", "execution_policy_version_id")
