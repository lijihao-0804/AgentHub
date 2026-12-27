"""Review 27. Online terminal observation and evaluation API boundaries."""

from datetime import UTC, datetime
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from sqlalchemy.dialects.postgresql import dialect
from sqlalchemy.exc import IntegrityError

from apps.api.routes import evaluation_v2 as api
from apps.worker.tasks import evaluation_online as worker
from packages.core.errors.exceptions import AgentHubError
from packages.evaluation.online import terminal
from packages.evaluation.online.scoring import score_online_observation
from packages.evaluation.online.service import OnlineEvaluationService


@pytest.mark.asyncio
async def test_defer_attention_then_observe_a_final_outcome_without_start(monkeypatch):
    workspace, run_id = uuid4(), uuid4()
    run = NS(
        thread_id=uuid4(), status="NEEDS_ATTENTION", started_at=None, completed_at=datetime.now(UTC)
    )
    db = AsyncMock()
    db.execute.return_value = NS(one_or_none=lambda: run)
    db.scalars.side_effect = [
        [
            NS(
                id=uuid4(),
                scorers={"ids": ["run_failure", "latency"]},
                salt="fixed",
                sample_rate_bps=10000,
            )
        ],
        [],
    ]
    sample = NS(id=uuid4(), state="SAMPLED", included=True, scores={}, thread_id=str(run.thread_id))
    record = AsyncMock(return_value=sample)
    process = AsyncMock()
    monkeypatch.setattr(OnlineEvaluationService, "record_sample", record)
    monkeypatch.setattr(OnlineEvaluationService, "process_sample", process)
    await terminal.observe(db, workspace, run_id)
    sql = str(
        db.execute.await_args.args[0].compile(
            dialect=dialect(), compile_kwargs={"literal_binds": True}
        )
    )
    assert "NEEDS_ATTENTION" not in sql
    record.assert_not_awaited()
    run.status = "FAILED"
    await terminal.observe(db, workspace, run_id)
    record.assert_awaited_once()
    process.assert_awaited_once()
    scores = score_online_observation(
        process.await_args.kwargs["observation"], ["latency", "run_failure"]
    )
    assert scores["latency"]["status"] == "NOT_AVAILABLE"
    assert scores["run_failure"]["value"] == 1


@pytest.mark.asyncio
async def test_sample_lock_only_for_unique_delivery():
    db = AsyncMock()
    sample = NS(state="SCORED")
    db.scalar.side_effect = [NS(salt="s", sample_rate_bps=10000), sample]
    result = await OnlineEvaluationService(db).record_sample(
        workspace_id=uuid4(), policy_id=uuid4(), source_run_id=uuid4(), thread_id=str(uuid4())
    )
    assert result is sample
    policy, lookup = [
        str(call.args[0].compile(dialect=dialect())) for call in db.scalar.await_args_list
    ]
    write = str(db.execute.await_args.args[0].compile(dialect=dialect()))
    assert "FOR UPDATE" not in policy
    assert "ON CONFLICT ON CONSTRAINT uq_eval_online_samples_run DO NOTHING" in write
    assert "source_run_id =" in lookup and "FOR UPDATE" in lookup


@pytest.mark.asyncio
async def test_expired_sweep_cannot_publish_or_clear_progress(monkeypatch):
    old = NS(local=NS(token=b"first"), name="lease", extend=AsyncMock(return_value=False))
    cache = AsyncMock()
    cache.eval.return_value = 1
    await worker._advance(cache, old, "cursor", "done", ttl=300)
    assert cache.eval.await_args.args[1:] == (2, "lease", "cursor", b"first", 300, "done")
    cache.eval.return_value = 0
    for options in ({}, {"value": "done", "ttl": 300}):
        with pytest.raises(worker._LeaseLost):
            await worker._advance(cache, old, "cursor", **options)
    monkeypatch.setattr(worker.asyncio, "sleep", AsyncMock())
    with pytest.raises(worker._LeaseLost):
        await worker._renew(old)
    old.extend.assert_awaited_once_with(120, replace_ttl=True)


def test_salt_is_unique_per_new_policy_and_explicit_values_are_retained():
    first, second = [api.OnlinePolicyCreateRequest(name="policy") for _ in range(2)]
    assert len(first.salt) == 32 and first.salt != second.salt
    assert api.OnlinePolicyCreateRequest(name="policy", salt="custom").salt == "custom"


@pytest.mark.asyncio
@pytest.mark.parametrize("actor", [None, ""])
async def test_missing_actor_is_an_authentication_error(actor):
    db = AsyncMock()
    context = NS(user_id=actor, permissions={"evaluation_manage"})
    with pytest.raises(AgentHubError) as denied:
        await api.create_online_policy(
            uuid4(), api.OnlinePolicyCreateRequest(name="p"), context, db
        )
    assert denied.value.status_code == 401
    db.flush.assert_not_awaited()
    db.commit.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("phase", ["flush", "commit"])
async def test_name_conflict_is_rolled_back_in_both_phases(phase):
    db = AsyncMock()
    db.add = lambda item: None
    context = NS(user_id=str(uuid4()), permissions={"evaluation_manage"})
    for code, expected in (("23505", AgentHubError), ("23503", IntegrityError)):
        error = Exception("synthetic")
        error.sqlstate = code
        getattr(db, phase).side_effect = IntegrityError("", {}, error)
        with pytest.raises(expected) as result:
            await api.create_online_policy(
                uuid4(), api.OnlinePolicyCreateRequest(name="p"), context, db
            )
        if expected is AgentHubError:
            assert result.value.status_code == 409
    assert db.rollback.await_count == 2


@pytest.mark.asyncio
async def test_scoring_list_and_status_require_same_read_permission():
    db = AsyncMock()
    for route in (api.list_scoring_runs, api.scoring_run_status):
        with pytest.raises(AgentHubError) as denied:
            await route(uuid4(), uuid4(), context=NS(permissions={"workspace_read"}), session=db)
        assert denied.value.status_code == 403
    db.scalars.assert_not_awaited()
    db.scalar.assert_not_awaited()
