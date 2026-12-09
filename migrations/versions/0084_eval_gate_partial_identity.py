"""Preserve V3 decision history with method-scoped partial unique indexes.

Revision ID: 0084_eval_gate_partial_identity
Revises: 0083_holdout_answer_grants
"""

import sqlalchemy as sa
from alembic import op

revision = "0084_eval_gate_partial_identity"
down_revision = "0083_holdout_answer_grants"
branch_labels = None
depends_on = None

_TABLE = "evaluation_release_gate_decisions"
_HISTORICAL_INDEX = "uq_eval_gate_decisions_nonv3_method"
_V3_INDEX = "uq_eval_gate_decisions_v3_hash"
_OLD_IDENTITY_CONSTRAINT = "uq_evaluation_gate_decisions_identity"
_DUPLICATE_NON_NULL_METHOD_GROUPS = sa.text(
    """
    SELECT count(*)
    FROM (
        SELECT 1
        FROM evaluation_release_gate_decisions
        WHERE method_version IS NOT NULL
        GROUP BY workspace_id, comparison_id, policy_id, method_version
        HAVING count(*) > 1
    ) AS duplicate_identity_groups
    """
)


def upgrade() -> None:
    # One revision transaction retains the ACCESS EXCLUSIVE lock until both replacement
    # indexes exist. No row is rewritten: existing rows remain valid under the new indexes.
    op.execute(f"LOCK TABLE {_TABLE} IN ACCESS EXCLUSIVE MODE")
    op.drop_constraint(_OLD_IDENTITY_CONSTRAINT, _TABLE, type_="unique")
    op.create_index(
        _HISTORICAL_INDEX,
        _TABLE,
        ["workspace_id", "comparison_id", "policy_id", "method_version"],
        unique=True,
        postgresql_where=sa.text(
            "method_version IS NOT NULL AND method_version <> 'release_gate_v3'"
        ),
    )
    op.create_index(
        _V3_INDEX,
        _TABLE,
        ["workspace_id", "comparison_id", "policy_id", "decision_hash"],
        unique=True,
        postgresql_where=sa.text("method_version = 'release_gate_v3'"),
    )


def downgrade() -> None:
    # The explicit table lock removes a race between the preflight and the old unique
    # constraint. The preflight and both index/constraint changes share this transaction,
    # so refusal or DDL failure leaves every row and the upgraded schema intact.
    op.execute(f"LOCK TABLE {_TABLE} IN ACCESS EXCLUSIVE MODE")
    duplicate_groups = op.get_bind().execute(_DUPLICATE_NON_NULL_METHOD_GROUPS).scalar_one()
    if duplicate_groups:
        raise RuntimeError(
            "Refusing to downgrade 0084_eval_gate_partial_identity: "
            f"{duplicate_groups} decision scope(s) contain multiple rows for one "
            "non-null method version. Restoring "
            "uq_evaluation_gate_decisions_identity would reject immutable V3 history. "
            "No rows were changed. Retain 0084 or preserve/separate those decisions "
            "before downgrading."
        )

    op.drop_index(_V3_INDEX, table_name=_TABLE)
    op.drop_index(_HISTORICAL_INDEX, table_name=_TABLE)
    op.create_unique_constraint(
        _OLD_IDENTITY_CONSTRAINT,
        _TABLE,
        ["workspace_id", "comparison_id", "policy_id", "method_version"],
    )
