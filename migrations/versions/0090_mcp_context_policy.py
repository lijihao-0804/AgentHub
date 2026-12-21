"""Opt-in MCP context signing and encrypted HTTP credentials."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "0090_mcp_context_policy"
down_revision = "0089_approval_quorum"
branch_labels = None
depends_on = None

TABLE = "mcp_connections"


def _replace_auth_checks(types: str, requires_secret: str) -> None:
    for suffix, condition in (
        ("auth_type", types),
        ("secret_matches_auth_type", f"({requires_secret}) = (secret_ciphertext IS NOT NULL)"),
    ):
        name = f"ck_mcp_connections_{suffix}"
        op.drop_constraint(name, TABLE, type_="check")
        op.create_check_constraint(name, TABLE, condition)


def upgrade() -> None:
    op.add_column(TABLE, sa.Column("context_policy", JSONB()))
    op.add_column(TABLE, sa.Column("auth_header", sa.String(64)))
    _replace_auth_checks(
        "auth_type IN ('NONE', 'BEARER', 'OAUTH2', 'CUSTOM_HEADER')", "auth_type <> 'NONE'"
    )
    op.create_check_constraint(
        "ck_mcp_connections_custom_header",
        TABLE,
        "(auth_type = 'CUSTOM_HEADER') = (auth_header IS NOT NULL)",
    )


def downgrade() -> None:
    # Refuse incompatible rows rather than silently changing their credentials.
    _replace_auth_checks("auth_type IN ('NONE', 'BEARER')", "auth_type = 'BEARER'")
    op.drop_constraint("ck_mcp_connections_custom_header", TABLE, type_="check")
    op.drop_column(TABLE, "auth_header")
    op.drop_column(TABLE, "context_policy")
