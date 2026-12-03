"""Add prefix regression dataset category.

Revision ID: 0062_prefix_regression_category
Revises: 0061_chunk_document_revision
"""

from __future__ import annotations

from alembic import op

revision = "0062_prefix_regression_category"
down_revision = "0061_chunk_document_revision"
branch_labels = None
depends_on = None

_OLD = (
    "category IN ('RETRIEVAL', 'KNOWLEDGE_QA', 'TOOL', 'NO_ANSWER', "
    "'APPROVAL', 'MULTI_STEP', 'FAILURE', 'INTERACTIVE')"
)
_NEW = (
    "category IN ('RETRIEVAL', 'KNOWLEDGE_QA', 'TOOL', 'NO_ANSWER', "
    "'APPROVAL', 'MULTI_STEP', 'FAILURE', 'INTERACTIVE', 'PREFIX_REGRESSION')"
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
