"""Add fact verification dataset category.

Revision ID: 0081_fact_verification
Revises: 0080_experiment_runtime_binding
"""

from __future__ import annotations

from alembic import op

revision = "0081_fact_verification"
down_revision = "0080_experiment_runtime_binding"
branch_labels = None
depends_on = None

_OLD = (
    "category IN ('RETRIEVAL', 'KNOWLEDGE_QA', 'TOOL', 'NO_ANSWER', "
    "'APPROVAL', 'MULTI_STEP', 'FAILURE', 'INTERACTIVE', 'PREFIX_REGRESSION')"
)
_NEW = (
    "category IN ('RETRIEVAL', 'KNOWLEDGE_QA', 'TOOL', 'NO_ANSWER', "
    "'APPROVAL', 'MULTI_STEP', 'FAILURE', 'INTERACTIVE', 'PREFIX_REGRESSION', "
    "'FACT_VERIFICATION')"
)


def upgrade() -> None:
    op.drop_constraint(
        "ck_evaluation_dataset_items_category",
        "evaluation_dataset_items",
        type_="check",
    )
    op.create_check_constraint(
        "ck_evaluation_dataset_items_category", "evaluation_dataset_items", _NEW
    )


def downgrade() -> None:
    op.drop_constraint(
        "ck_evaluation_dataset_items_category",
        "evaluation_dataset_items",
        type_="check",
    )
    op.create_check_constraint(
        "ck_evaluation_dataset_items_category", "evaluation_dataset_items", _OLD
    )
