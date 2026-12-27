"""Keep organization invitations separate from effective memberships."""

import sqlalchemy as sa
from alembic import op

revision = "0109_org_invites"
down_revision = "0108_business_trials"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "organization_invitations",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("organization_id", sa.Uuid(), nullable=False),
        sa.Column("inviter_id", sa.Uuid(), nullable=False),
        sa.Column(
            "user_id", sa.Uuid(), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False
        ),
        sa.Column("role", sa.String(16), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("role IN ('OWNER', 'ADMIN', 'MEMBER')", name="ck_org_invite_role"),
        sa.ForeignKeyConstraint(
            ["organization_id", "inviter_id"],
            ["organization_memberships.organization_id", "organization_memberships.user_id"],
            ondelete="CASCADE",
            name="fk_org_invite_inviter",
        ),
        sa.UniqueConstraint("user_id", "organization_id", name="uq_org_invite_recipient"),
    )


def downgrade() -> None:
    op.drop_table("organization_invitations")
