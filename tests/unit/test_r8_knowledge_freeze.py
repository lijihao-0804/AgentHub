"""Exercise the real identity map without a database server or concurrent locks."""

from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session

from packages.core.errors.exceptions import AgentHubError
from packages.evaluation.experiments import ExperimentService
from packages.evaluation.models import EvaluationExperiment


@pytest.mark.asyncio
@pytest.mark.parametrize("autoflush", [True, False])
@pytest.mark.parametrize("dirty", [False, True])
@pytest.mark.parametrize("finalized", [False, True])
async def test_locked_experiment_respects_database_and_local_edits(dirty, finalized, autoflush):
    engine = create_engine("sqlite://")
    workspace, experiment_id = uuid4(), uuid4()
    context = SimpleNamespace(workspace_id=str(workspace), permissions={"evaluation_manage"})
    service = ExperimentService()
    # Only the columns involved in this test need values. The production DDL
    # uses PostgreSQL JSONB defaults, so build a projection for SQLite.
    columns = ", ".join(column.name for column in EvaluationExperiment.__table__.columns)
    with engine.begin() as conn:
        conn.exec_driver_sql(f"CREATE TABLE evaluation_experiments ({columns})")
        conn.exec_driver_sql(
            "INSERT INTO evaluation_experiments (id, workspace_id, status, description)"
            " VALUES (?, ?, 'DRAFT', 'original')",
            (experiment_id.hex, workspace.hex),
        )
    with Session(engine, expire_on_commit=False) as local:
        cached = local.get(EvaluationExperiment, experiment_id)
        local.commit()
        if finalized:
            with engine.begin() as other:
                other.exec_driver_sql("UPDATE evaluation_experiments SET status='READY'")
        if dirty:
            cached.description = "pending"
        session = SimpleNamespace(
            scalar=AsyncMock(wraps=local.scalar),
            flush=AsyncMock(wraps=local.flush),
            identity_map=local.identity_map,
            identity_key=local.identity_key,
            dirty=local.dirty,
        )
        with nullcontext() if autoflush else local.no_autoflush:
            if finalized:
                with pytest.raises(AgentHubError) as error:
                    await service.finalize_experiment(
                        session, context=context, experiment_id=experiment_id
                    )
                assert error.value.code == "EVALUATION_EXPERIMENT_IMMUTABLE"
                assert error.value.status_code == 409
                if dirty:
                    assert cached in local.dirty
                assert local.scalar(text("SELECT description FROM evaluation_experiments")) == (
                    "original"
                )
            else:
                result = await service.get_experiment(
                    session, context=context, experiment_id=experiment_id, for_update=True
                )
                assert result is cached and result.status == "DRAFT"
            assert cached.description == ("pending" if dirty else "original")
    engine.dispose()
