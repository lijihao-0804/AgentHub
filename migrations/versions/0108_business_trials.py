"""Permit only versioned synthetic transaction fixtures in native interactive runs."""

from alembic import op

revision = "0108_business_trials"
down_revision = "0107_sandbox_v2"
branch_labels = None
depends_on = None

_TABLE = "evaluation_interactive_episodes"
_REF = "ck_interactive_episodes_fixture_ref"
_KIND = "ck_interactive_episodes_environment_kind"
_PREVIOUS = {
    _REF: "fixture_ref IN ('support_customer', 'ops_service', 'analytics_warehouse')",
    _KIND: (
        "(fixture_ref = 'support_customer' AND env_kind = 'support_fixture' AND "
        "env_version = 'environment-v2') OR (fixture_ref = 'ops_service' AND env_kind ="
        " 'ops_fixture' AND env_version IN ('sandbox-v1', 'sandbox-v2')) OR (fixture_ref = "
        "'analytics_warehouse' AND env_kind = 'analytics_fixture' AND env_version IN "
        "('sandbox-v1', 'sandbox-v2'))"
    ),
}
_TRIALS = "'refund_synthetic', 'education_synthetic', 'research_synthetic'"
_CURRENT = {
    _REF: _PREVIOUS[_REF][:-1] + f", {_TRIALS})",
    _KIND: _PREVIOUS[_KIND] + f" OR (fixture_ref IN ({_TRIALS}) AND "
    "env_kind = 'business_fixture' AND env_version = 'transaction-v1')",
}


def _replace(conditions):
    for name, sql in conditions.items():
        op.drop_constraint(name, _TABLE, type_="check")
        op.create_check_constraint(name, _TABLE, sql)


def upgrade() -> None:
    _replace(_CURRENT)


def downgrade() -> None:
    op.execute("""DO $$ BEGIN
        IF EXISTS (SELECT 1 FROM evaluation_interactive_episodes
                   WHERE env_version = 'transaction-v1')
        THEN RAISE EXCEPTION 'Cannot downgrade while business trial episodes exist';
        END IF;
    END $$""")
    _replace(_PREVIOUS)
