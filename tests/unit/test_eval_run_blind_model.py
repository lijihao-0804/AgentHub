from importlib import import_module
from io import StringIO
from itertools import combinations

import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy.dialects.postgresql import JSONB

from packages.control_plane.models import User
from packages.evaluation.models import EvaluationExperimentRun, EvaluationRunBlindReview

TABLE = EvaluationRunBlindReview.__table__
PEOPLE = ("submitter_id", "reviewer_a_id", "reviewer_b_id", "adjudicator_id")


def test_blind_review_scope_and_participants():
    scope = ["workspace_id", "experiment_run_id"]
    assert any(
        isinstance(c, sa.UniqueConstraint) and c.columns.keys() == scope for c in TABLE.constraints
    )
    run_fk = next(f for f in TABLE.foreign_key_constraints if f.column_keys == scope)
    assert [e.column for e in run_fk.elements] == [
        EvaluationExperimentRun.__table__.c.workspace_id,
        EvaluationExperimentRun.__table__.c.id,
    ]
    for role in PEOPLE:
        assert TABLE.c[role].references(User.__table__.c.id)
    checks = {
        c.name: str(c.sqltext) for c in TABLE.constraints if isinstance(c, sa.CheckConstraint)
    }
    for left, right in combinations(PEOPLE, 2):
        assert f"{left} <> {right}" in checks["ck_eval_blind_reviews_distinct_people"]
    assert checks["ck_eval_blind_reviews_status"] == (
        "status IN ('REVIEWING', 'ADJUDICATING', 'COMPLETED')"
    )


def test_blind_review_storage_contract():
    uuids = {"id", "workspace_id", "experiment_run_id", *PEOPLE, "nonce"}
    payloads = {"reviews", "adjudication", "summary"}
    assert set(TABLE.c.keys()) == uuids | payloads | {
        "plan_hash",
        "status",
        "created_at",
        "completed_at",
    }
    assert {c.name for c in TABLE.c if c.nullable} == {"adjudication", "summary", "completed_at"}
    assert all(isinstance(TABLE.c[key].type, sa.Uuid) for key in uuids)
    assert all(isinstance(TABLE.c[key].type, JSONB) for key in payloads)
    assert TABLE.c.plan_hash.type.length == 64
    assert str(TABLE.c.reviews.server_default.arg) == "'{}'::jsonb"
    assert TABLE.c.created_at.type.timezone and TABLE.c.completed_at.type.timezone


def test_blind_review_offline_postgresql_migration():
    migration = import_module("migrations.versions.0098_eval_run_blind_reviews")
    assert migration.down_revision == "0097_eval_case_agent_run"
    output = StringIO()
    context = MigrationContext.configure(
        dialect_name="postgresql", opts={"as_sql": True, "output_buffer": output}
    )
    with Operations.context(context):
        migration.upgrade()
        migration.downgrade()
    ddl = output.getvalue()
    assert f"CREATE TABLE {TABLE.name}" in ddl
    assert all(f"CONSTRAINT {c.name} " in ddl for c in TABLE.constraints if c.name)
    assert f"DROP TABLE {TABLE.name}" in ddl
