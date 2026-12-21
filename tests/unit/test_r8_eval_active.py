"""Inject cancel at the two boundaries around a completed runtime call."""

from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from packages.evaluation import runner
from packages.evaluation.execution.contracts import CaseExecutionObservation
from tests.unit.test_eval07_runner import harness

__all__ = ["harness"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "order",
    [
        "cancel_first",
        "settle_first",
        "monitor_first",
        "stale",
        "wrong_link",
        "expired",
        "nonterminal",
        "controlled",
        "still_running",
    ],
)
async def test_active_cancellation_settlement(harness, monkeypatch, order):
    worker, db, _ = harness
    run = db.value
    case = db.add()
    db.add("PENDING")
    case.agent_run_id = uuid4()
    case.workspace_id = run.workspace_id
    db.connection.exec_driver_sql(
        f"UPDATE {db.cases} SET agent_run_id=? WHERE id=?",
        (case.agent_run_id.hex, case.id.hex),
    )
    fence = dict(run_id=run.id, owner="worker", generation=3)
    result = CaseExecutionObservation(
        observation={
            "driver_kind": "controlled" if order == "controlled" else "runtime",
            "observed_agent_status": "RUNNING" if order == "nonterminal" else "SUCCEEDED",
            "answer_hash": "live",
        },
        agent_run_id=uuid4() if order == "wrong_link" else case.agent_run_id,
        total_tokens=15,
    )

    async def scalar(stmt):
        entity = stmt.column_descriptions[0]["expr"]
        if entity is runner.EvaluationExperimentRun:
            return run
        if entity is runner.EvaluationExperimentCaseResult.id:
            return db.connection.scalar(stmt)
        if entity is runner.EvaluationDatasetItem:
            return SimpleNamespace(category="KNOWLEDGE_QA")
        if entity is runner.AgentRun:
            return SimpleNamespace(status="RUNNING" if order == "still_running" else "SUCCEEDED")
        return None

    monkeypatch.setattr(db, "scalar", scalar)
    monkeypatch.setattr(db, "get", AsyncMock(return_value=case), raising=False)
    monkeypatch.setattr(db, "flush", AsyncMock(), raising=False)
    recovered = CaseExecutionObservation(
        observation={"observed_agent_status": "SUCCEEDED", "answer_hash": "recovered"},
        agent_run_id=case.agent_run_id,
        total_tokens=15,
    )
    project = AsyncMock(return_value=recovered)
    monkeypatch.setattr(runner, "recover_runtime_case", project)
    if order == "settle_first":
        assert await worker.complete_case(db, case_id=case.id, observation=result, **fence)
    db.connection.exec_driver_sql(f"UPDATE {db.runs} SET status='CANCEL_REQUESTED'")
    run.status = "CANCEL_REQUESTED"
    db.connection.commit()
    assert await worker._active_case(db, run, case) is None
    if order == "stale":
        db.connection.exec_driver_sql(f"UPDATE {db.runs} SET lease_generation=4")
    if order == "expired":
        db.connection.exec_driver_sql(f"UPDATE {db.runs} SET lease_expires_at='2000-01-01'")
    if order in {"stale", "wrong_link", "expired", "nonterminal", "controlled"}:
        assert not await worker.complete_case(db, case_id=case.id, observation=result, **fence)
        assert db.statuses() == ["RUNNING", "PENDING"]
        return
    if order == "cancel_first":
        assert await worker.complete_case(db, case_id=case.id, observation=result, **fence)
    assert await worker._finish_run(db, **fence)
    assert run.status == "CANCELLED"
    if order == "still_running":
        project.assert_not_awaited()
        assert db.statuses() == ["CANCELLED", "CANCELLED"]
        return
    assert db.statuses() == ["SUCCEEDED", "CANCELLED"]
    assert project.await_count == int(order == "monitor_first")
    assert not await worker.complete_case(db, case_id=case.id, observation=result, **fence)
    assert db.connection.exec_driver_sql(
        "SELECT total_tokens, json_extract(observation,'$.answer_hash') "
        f"FROM {db.cases} WHERE id=?",
        (case.id.hex,),
    ).one() == (15, "recovered" if order == "monitor_first" else "live")
