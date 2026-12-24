"""Keep historical sandbox episodes alongside version 2 observations."""

from alembic import op

revision = "0107_sandbox_v2"
down_revision = "0106_external_evaluation"
branch_labels = None
depends_on = None

_TABLE = "evaluation_interactive_episodes"
_CHECK = "ck_interactive_episodes_environment_kind"
_PREVIOUS = (
    "(fixture_ref = 'support_customer' AND env_kind = 'support_fixture' AND "
    "env_version = 'environment-v2') OR (fixture_ref = 'ops_service' AND env_kind ="
    " 'ops_fixture' AND env_version = 'sandbox-v1') OR (fixture_ref = "
    "'analytics_warehouse' AND env_kind = 'analytics_fixture' AND env_version = "
    "'sandbox-v1')"
)
_CURRENT = _PREVIOUS.replace(
    "env_version = 'sandbox-v1'", "env_version IN ('sandbox-v1', 'sandbox-v2')"
)


def _replace(condition: str) -> None:
    op.drop_constraint(_CHECK, _TABLE, type_="check")
    op.create_check_constraint(_CHECK, _TABLE, condition)


def upgrade() -> None:
    _replace(_CURRENT)


def downgrade() -> None:
    op.execute("""DO $$ BEGIN
        IF EXISTS (SELECT 1 FROM evaluation_interactive_episodes WHERE env_version = 'sandbox-v2')
        THEN RAISE EXCEPTION 'Cannot downgrade while sandbox-v2 episodes exist';
        END IF;
    END $$""")
    _replace(_PREVIOUS)
