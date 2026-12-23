"""Offline PostgreSQL contracts for the metadata used by alembic check."""

import runpy
from unittest.mock import patch

import pytest
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql
from sqlalchemy.schema import CreateIndex

PG = postgresql.dialect()


@pytest.fixture(scope="module")
def metadata() -> sa.MetaData:
    # Exercise the real model registration list without opening a database.
    with patch("alembic.context") as context:
        context.config.config_file_name = None
        context.is_offline_mode.return_value = True
        runpy.run_module("migrations.env")
        return context.configure.call_args.kwargs["target_metadata"]


def _columns(table: sa.Table) -> dict[str, tuple[str, bool]]:
    return {c.name: (c.type.compile(dialect=PG), c.nullable) for c in table.columns}


def _index(table: sa.Table, name: str) -> str:
    indexes = {index.name: index for index in table.indexes}
    return str(CreateIndex(indexes[name]).compile(dialect=PG))


def test_0087_run_scan_predicates(metadata: sa.MetaData) -> None:
    runs = metadata.tables["agent_runs"]
    assert _index(runs, "ix_agent_runs_expired_lease") == (
        "CREATE INDEX ix_agent_runs_expired_lease ON agent_runs "
        "(execution_lease_expires_at, id) WHERE execution_owner IS NOT NULL"
    )
    # NEEDS_ATTENTION must remain available for reconciliation.
    assert _index(runs, "ix_agent_runs_retention") == (
        "CREATE INDEX ix_agent_runs_retention ON agent_runs "
        "(workspace_id, completed_at, id) WHERE status IN ('SUCCEEDED', 'FAILED', 'CANCELLED')"
    )


def test_0087_archive_survives_source_deletion(metadata: sa.MetaData) -> None:
    archive = metadata.tables["agent_run_retention_archives"]
    assert _columns(archive) == {
        "id": ("BIGINT", False),
        "workspace_id": ("UUID", False),
        "run_id": ("UUID", False),
        "source_table": ("VARCHAR(32)", False),
        "payload": ("JSONB", False),
        "archived_at": ("TIMESTAMP WITH TIME ZONE", False),
    }
    assert archive.primary_key.columns.keys() == ["id"]
    assert archive.c.id.identity is not None
    assert not archive.c.id.identity.always
    assert str(archive.c.archived_at.server_default.arg.compile(dialect=PG)) == "now()"
    assert not archive.foreign_keys
    assert _index(archive, "ix_run_archive_workspace_run") == (
        "CREATE INDEX ix_run_archive_workspace_run ON agent_run_retention_archives "
        "(workspace_id, run_id)"
    )


def test_0094_hourly_metrics_columns(metadata: sa.MetaData) -> None:
    hourly = metadata.tables["run_metrics_hourly"]
    counts = (
        "runs succeeded failed cancelled needs_attention token_count input_count "
        "output_count cached_count cache_samples cost_count successful_cost_count "
        "estimated_count exact_count"
    )
    totals = "tokens input_tokens output_tokens cached_tokens cache_hits cache_prompt"
    assert _columns(hourly) == {
        "workspace_id": ("UUID", False),
        "hour_start": ("TIMESTAMP WITH TIME ZONE", False),
        "agent_version_id": ("UUID", True),
        "currency": ("VARCHAR(3)", True),
        "failure_code": ("TEXT", True),
        "durations": ("NUMERIC[]", True),
        "cost": ("NUMERIC", True),
        "successful_cost": ("NUMERIC", True),
        **{name: ("BIGINT", False) for name in counts.split()},
        **{name: ("BIGINT", True) for name in totals.split()},
    }
    (fk,) = hourly.foreign_keys
    assert fk.parent is hourly.c.workspace_id
    assert fk.column is metadata.tables["workspaces"].c.id
    assert fk.ondelete == "CASCADE"


def test_0094_empty_hour_is_a_unique_nullable_group(metadata: sa.MetaData) -> None:
    hourly = metadata.tables["run_metrics_hourly"]
    assert not hourly.primary_key.columns
    checks = {
        str(c.sqltext.compile(dialect=PG, compile_kwargs={"literal_binds": True}))
        for c in hourly.constraints
        if isinstance(c, sa.CheckConstraint)
    }
    assert "(runs = 0) = (agent_version_id IS NULL)" in checks
    assert _index(hourly, "ix_run_metrics_hourly_workspace_hour") == (
        "CREATE UNIQUE INDEX ix_run_metrics_hourly_workspace_hour ON run_metrics_hourly "
        "(workspace_id, hour_start, agent_version_id, currency, failure_code) NULLS NOT DISTINCT"
    )
