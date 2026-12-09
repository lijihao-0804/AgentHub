"""Extend workspace roles and bind membership ownership with composite FKs.

Revision ID: 0082_workspace_governance
Revises: 0081_fact_verification
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0082_workspace_governance"
down_revision = "0081_fact_verification"
branch_labels = None
depends_on = None

_OLD = "role IN ('DEVELOPER', 'VIEWER')"
_NEW = (
    "role IN ('DEVELOPER', 'VIEWER', 'APPROVER', 'RECONCILER', 'RELEASE_MANAGER')"
)


def upgrade() -> None:
    op.execute(
        """
        DELETE FROM workspace_memberships AS membership
        USING workspaces AS workspace
        WHERE membership.workspace_id = workspace.id
          AND NOT EXISTS (
            SELECT 1
            FROM organization_memberships AS organization_membership
            WHERE organization_membership.organization_id = workspace.organization_id
              AND organization_membership.user_id = membership.user_id
          )
        """
    )
    op.drop_constraint(
        "ck_workspace_membership_role",
        "workspace_memberships",
        type_="check",
    )
    op.create_check_constraint(
        "ck_workspace_membership_role",
        "workspace_memberships",
        _NEW,
    )
    op.add_column(
        "workspace_memberships",
        sa.Column(
            "organization_id",
            postgresql.UUID(as_uuid=True),
            nullable=True,
        ),
    )
    op.execute(
        """
        CREATE FUNCTION workspace_membership_fill_organization() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
          SELECT organization_id
          INTO NEW.organization_id
          FROM workspaces
          WHERE id = NEW.workspace_id;
          RETURN NEW;
        END;
        $$;

        CREATE TRIGGER workspace_membership_fill_organization
        BEFORE INSERT OR UPDATE OF workspace_id ON workspace_memberships
        FOR EACH ROW EXECUTE FUNCTION workspace_membership_fill_organization();
        """
    )
    op.execute(
        """
        UPDATE workspace_memberships AS membership
        SET organization_id = workspace.organization_id
        FROM workspaces AS workspace
        WHERE membership.workspace_id = workspace.id
        """
    )
    op.alter_column("workspace_memberships", "organization_id", nullable=False)
    op.create_index(
        "ix_workspace_memberships_organization_id_user_id",
        "workspace_memberships",
        ["organization_id", "user_id"],
    )
    op.create_unique_constraint(
        "uq_workspaces_id_organization_id",
        "workspaces",
        ["id", "organization_id"],
    )
    op.create_foreign_key(
        "fk_workspace_membership_workspace_organization",
        "workspace_memberships",
        "workspaces",
        ["workspace_id", "organization_id"],
        ["id", "organization_id"],
        ondelete="CASCADE",
    )
    op.create_foreign_key(
        "fk_workspace_membership_organization_member",
        "workspace_memberships",
        "organization_memberships",
        ["organization_id", "user_id"],
        ["organization_id", "user_id"],
        ondelete="CASCADE",
    )


def downgrade() -> None:
    op.drop_constraint(
        "fk_workspace_membership_organization_member",
        "workspace_memberships",
        type_="foreignkey",
    )
    op.drop_constraint(
        "fk_workspace_membership_workspace_organization",
        "workspace_memberships",
        type_="foreignkey",
    )
    op.drop_constraint(
        "uq_workspaces_id_organization_id",
        "workspaces",
        type_="unique",
    )
    op.drop_index(
        "ix_workspace_memberships_organization_id_user_id",
        table_name="workspace_memberships",
    )
    op.execute(
        """
        DROP TRIGGER workspace_membership_fill_organization
        ON workspace_memberships;
        DROP FUNCTION workspace_membership_fill_organization();
        """
    )
    op.drop_column("workspace_memberships", "organization_id")
    op.drop_constraint(
        "ck_workspace_membership_role",
        "workspace_memberships",
        type_="check",
    )
    op.create_check_constraint(
        "ck_workspace_membership_role",
        "workspace_memberships",
        _OLD,
    )
