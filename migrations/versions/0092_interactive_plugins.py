"""Bind each interactive fixture to its durable environment and simulator versions."""

from alembic import op

revision = "0092_interactive_plugins"
down_revision = "0091_workspace_rls"
branch_labels = None
depends_on = None

_TABLE = "evaluation_interactive_episodes"
_PREVIOUS = {
    "ck_interactive_episodes_fixture_ref": ("fixture_ref = 'support_customer'"),
    "ck_interactive_episodes_environment_kind": ("env_kind = 'support_fixture'"),
    "ck_interactive_episodes_protocol_versions": (
        "env_version = 'environment-v2' AND simulator_version = "
        "'scripted-disclosure-v1' AND driver_version = 'interactive-driver-v2'"
    ),
    "ck_interactive_episodes_customer_binding": (
        "(customer_id IS NULL AND customer_ref IS NULL AND fixture_created_at IS NULL) "
        "OR (customer_id IS NOT NULL AND customer_ref IS NOT NULL AND "
        "fixture_created_at IS NOT NULL)"
    ),
}
_CURRENT = {
    "ck_interactive_episodes_fixture_ref": (
        "fixture_ref IN ('support_customer', 'ops_service', 'analytics_warehouse')"
    ),
    "ck_interactive_episodes_environment_kind": (
        "(fixture_ref = 'support_customer' AND env_kind = 'support_fixture' AND "
        "env_version = 'environment-v2') OR (fixture_ref = 'ops_service' AND env_kind ="
        " 'ops_fixture' AND env_version = 'sandbox-v1') OR (fixture_ref = "
        "'analytics_warehouse' AND env_kind = 'analytics_fixture' AND env_version = "
        "'sandbox-v1')"
    ),
    "ck_interactive_episodes_protocol_versions": (
        "simulator_version IN ('scripted-disclosure-v1', 'dynamic-persona-v1') AND "
        "driver_version = 'interactive-driver-v2'"
    ),
    "ck_interactive_episodes_customer_binding": (
        "(customer_id IS NULL AND customer_ref IS NULL AND (fixture_created_at IS NULL "
        "OR fixture_ref <> 'support_customer')) OR (fixture_ref = 'support_customer' "
        "AND customer_id IS NOT NULL AND customer_ref IS NOT NULL AND "
        "fixture_created_at IS NOT NULL)"
    ),
}


def _replace(checks):
    for name, condition in checks.items():
        op.drop_constraint(name, _TABLE, type_="check")
        op.create_check_constraint(name, _TABLE, condition)


def upgrade():
    _replace(_CURRENT)


def downgrade():
    # PostgreSQL rejects incompatible retained episodes instead of deleting evidence.
    _replace(_PREVIOUS)
