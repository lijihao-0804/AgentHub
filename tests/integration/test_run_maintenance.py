"""Only run against a disposable, checkpoint-bootstrapped PostgreSQL test DB."""

import asyncio
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from sqlalchemy import select, text

from apps.worker.tasks import run_retention as retention
from packages.agent_runtime.adapters.langgraph.checkpoint import checkpoint_thread_id
from packages.agent_runtime.event_store import append_run_terminal_event
from packages.agent_runtime.models import AgentRun, AgentRunEvent, RunStep
from packages.approvals.models import Approval
from packages.approvals.reconciliation import ApprovalReconciliationService
from packages.evaluation.interactive_lifecycle import InteractiveLifecycle
from tests.integration.test_approval_reconcile import _claimed_action
from tests.integration.test_hidden_runtime_recovery import seed_run
from tests.integration.test_m5a_approval_runtime import TEST_DATABASE_URL
from tests.integration.test_m5a_approval_runtime import db_factory as db_factory
from tests.integration.test_m5a_approval_runtime import migrated_database as migrated_database
from tests.support.ae6b_lifecycle import (
    create_bound_episode_turn,
    create_owned_lifecycle_cases,
    reserve_episode,
)

pytestmark = [
    pytest.mark.integration,
    pytest.mark.asyncio,
    pytest.mark.skipif(not TEST_DATABASE_URL, reason="isolated PostgreSQL required"),
]


async def test_expired_lease_preempts_older_runs_and_only_fences_once(db_factory):
    _, _, _, lost_id, action = await _claimed_action(db_factory)
    _, live = await seed_run(db_factory)
    _, stale = await seed_run(db_factory)
    now = datetime.now(UTC)
    async with db_factory.begin() as s:
        for run_id in (lost_id, live.id, stale.id):
            run = await s.get(AgentRun, run_id)
            run.status = "RUNNING"
            run.started_at = now if run_id == lost_id else now - timedelta(hours=2)
            if run_id != stale.id:
                run.execution_owner = "owner"
                run.execution_lease_expires_at = (
                    now if run_id == lost_id else now + timedelta(hours=1)
                )

    seen = []

    class Probe:
        async def has_checkpoint(self, workspace_id, run_id):
            seen.append(run_id)
            return True

    service = ApprovalReconciliationService(db_factory, checkpoint_probe=Probe())
    stats = await service.reconcile_candidates(batch_size=1)
    assert stats == {"changed": 1, "scanned": 1, "errors": 0}
    assert not seen
    await service.reconcile_candidates(batch_size=10000)
    assert stale.id in seen and live.id not in seen and lost_id not in seen
    async with db_factory() as s:
        lost = await s.get(AgentRun, lost_id)
        assert lost.status == "NEEDS_ATTENTION" and lost.execution_owner is None
        assert not lost.resume_pending and lost.completed_at
        assert (await s.get(Approval, action.id)).execution_status == "UNKNOWN_OUTCOME"
        assert (await s.get(AgentRun, live.id)).reconciled_at is None
        assert (
            len(
                (
                    await s.scalars(
                        select(RunStep).where(
                            RunStep.agent_run_id == lost_id, RunStep.kind == "RECONCILIATION"
                        )
                    )
                ).all()
            )
            == 1
        )


async def test_concurrent_expiry_and_live_takeover_during_probe(db_factory):
    _, run = await seed_run(db_factory)
    _, takeover = await seed_run(db_factory)
    async with db_factory.begin() as s:
        lost = await s.get(AgentRun, run.id)
        lost.execution_owner = "gone"
        lost.execution_lease_expires_at = datetime.now(UTC) - timedelta(seconds=1)
        (await s.get(AgentRun, takeover.id)).started_at = datetime.now(UTC) - timedelta(hours=1)

    class Probe:
        async def has_checkpoint(self, workspace_id, run_id):
            if run_id == takeover.id:
                async with db_factory.begin() as s:
                    active = await s.get(AgentRun, run_id)
                    active.execution_owner = "new"
                    active.execution_lease_expires_at = datetime.now(UTC) + timedelta(minutes=2)
                return False
            return True

    service = ApprovalReconciliationService(db_factory, checkpoint_probe=Probe())
    results = await asyncio.gather(
        *(service.reconcile_candidates(batch_size=1000) for _ in range(2))
    )
    assert not any(r["errors"] for r in results)
    async with db_factory() as s:
        assert (await s.get(AgentRun, takeover.id)).status == "RUNNING"
        assert (await s.get(AgentRun, run.id)).failure_code == "RUN_EXECUTION_LEASE_EXPIRED"
        assert (
            len(
                (
                    await s.scalars(
                        select(AgentRunEvent).where(AgentRunEvent.agent_run_id == run.id)
                    )
                ).all()
            )
            == 1
        )


async def _finish(factory, run_id):
    async with factory.begin() as s:
        run = await s.get(AgentRun, run_id)
        run.status = "SUCCEEDED"
        run.completed_at = datetime.now(UTC) - timedelta(days=35)
        run.event_log_complete = True
        run.waiting_approval_id = None
        run.resume_pending = False
        await append_run_terminal_event(s, run, request_id="retention")


async def test_archive_rollback_thread_scope_and_redelivery(db_factory, monkeypatch):
    _, run = await seed_run(db_factory)
    await _finish(db_factory, run.id)
    workspace = run.workspace_id
    other = checkpoint_thread_id(uuid4(), run.id)
    thread = checkpoint_thread_id(workspace, run.id)
    async with db_factory.begin() as s:
        for key in [thread, other]:
            await s.execute(
                text("""
                INSERT INTO langgraph_checkpoint.checkpoints
                (thread_id,checkpoint_ns,checkpoint_id,checkpoint) VALUES (:t,'nested','1','{}')
            """),
                {"t": key},
            )
        await s.execute(
            text("""
            INSERT INTO langgraph_checkpoint.checkpoint_blobs
            (thread_id,channel,version,type,blob) VALUES (:t,'a','1','bytes',decode('00ff','hex'))
        """),
            {"t": thread},
        )
        await s.execute(
            text("""
            INSERT INTO langgraph_checkpoint.checkpoint_writes
            (thread_id,checkpoint_id,task_id,idx,channel,blob)
            VALUES (:t,'1','task',0,'a',decode('ff','hex'))
        """),
            {"t": thread},
        )
    archive = retention.archive_batch
    assert await archive(db_factory, workspace, 36) == 0
    with monkeypatch.context() as patch:
        patch.setitem(retention._MOVES, "agent_run_events", text("SELECT 1, 0"))
        with pytest.raises(RuntimeError, match="Incomplete"):
            await archive(db_factory, workspace, 30)
    assert sorted(
        await asyncio.gather(archive(db_factory, workspace, 30), archive(db_factory, workspace, 30))
    ) == [0, 4]
    assert await archive(db_factory, workspace, 30) == 0
    async with db_factory() as s:
        rows = dict(
            (
                await s.execute(
                    text("""
            SELECT source_table,payload FROM agent_run_retention_archives
            WHERE workspace_id=:w AND run_id=:r
        """),
                    {"w": workspace, "r": run.id},
                )
            ).all()
        )
        assert rows["checkpoint_blobs"]["blob"] == r"\x00ff"
        assert rows["checkpoints"]["checkpoint_ns"] == "nested"
        assert rows["agent_run_events"]["event_type"] == "run.completed"
        assert rows["checkpoint_writes"]["task_id"] == "task"
        assert not (await s.get(AgentRun, run.id)).event_log_complete
        assert (
            await s.scalar(
                text("SELECT count(*) FROM langgraph_checkpoint.checkpoints WHERE thread_id=:t"),
                {"t": other},
            )
            == 1
        )


async def test_active_episode_and_unresolved_action_protected(db_factory):
    owned = (await create_owned_lifecycle_cases(db_factory, repetitions=1))[0]
    lifecycle = InteractiveLifecycle(db_factory)
    episode = await reserve_episode(lifecycle, owned)
    await lifecycle.create_fixture(owned.identity)
    bound = await create_bound_episode_turn(db_factory, owned, episode, opening="retained")
    await _finish(db_factory, bound.run.id)
    assert await retention.archive_batch(db_factory, bound.run.workspace_id, 1) == 0
    _, _, _, run_id, action = await _claimed_action(db_factory)
    await _finish(db_factory, run_id)
    assert await retention.archive_batch(db_factory, action.workspace_id, 1) == 0


async def test_pending_approval_protects_even_terminal_run(db_factory):
    from tests.integration.test_approval_resume_and_binding_safety import (
        _seed_approval,
        _waiting_approval,
    )

    base, gateway = await _seed_approval(db_factory)
    _, _, waiting, approval = await _waiting_approval(db_factory, base, gateway)
    await _finish(db_factory, waiting.run_id)
    assert await retention.archive_batch(db_factory, approval.workspace_id, 1) == 0
    async with db_factory() as s:
        assert (await s.get(Approval, approval.id)).decision_status == "PENDING"
        assert await s.scalar(
            select(AgentRunEvent.id).where(AgentRunEvent.agent_run_id == waiting.run_id)
        )


async def test_batch_limit_terminal_allowlist_and_online_scoring(db_factory):
    from packages.evaluation.online.models import EvaluationOnlinePolicy, EvaluationOnlineSample

    _, first = await seed_run(db_factory)
    workspace = first.workspace_id
    await _finish(db_factory, first.id)
    async with db_factory.begin() as s:
        runs = [
            AgentRun(
                workspace_id=workspace,
                agent_version_id=first.agent_version_id,
                input_text="fixture",
                created_by=first.created_by,
            )
            for _ in range(4)
        ]
        s.add_all(runs)
        policy = EvaluationOnlinePolicy(
            workspace_id=workspace,
            name="fixture",
            sample_rate_bps=10000,
            salt="fixture",
            created_by=first.created_by,
        )
        s.add(policy)
        await s.flush()
        sample = EvaluationOnlineSample(
            workspace_id=workspace, policy_id=policy.id, source_run_id=runs[0].id, included=True
        )
        s.add(sample)
    for run in runs:
        await _finish(db_factory, run.id)
    async with db_factory.begin() as s:
        (await s.get(AgentRun, runs[1].id)).status = "NEEDS_ATTENTION"
        (await s.get(AgentRun, runs[2].id)).status = "RUNNING"
        (await s.get(AgentRun, runs[3].id)).status = "FAILED"
    for expected in [1, 1, 0]:
        assert await retention.archive_batch(db_factory, workspace, 30, batch_size=1) == expected
    async with db_factory.begin() as s:
        assert set(
            await s.scalars(
                select(AgentRunEvent.agent_run_id).where(AgentRunEvent.workspace_id == workspace)
            )
        ) == {r.id for r in runs[:3]}
        (await s.get(EvaluationOnlineSample, sample.id)).state = "SCORED"
    assert await retention.archive_batch(db_factory, workspace, 30) == 1


async def test_expired_terminal_lease_releases_archive_without_rewriting_result(db_factory):
    _, run = await seed_run(db_factory)
    await _finish(db_factory, run.id)
    async with db_factory.begin() as s:
        row = await s.get(AgentRun, run.id)
        row.execution_owner = "crashed-after-commit"
        row.execution_lease_expires_at = datetime.now(UTC) - timedelta(seconds=1)

    class Probe:
        async def has_checkpoint(self, workspace_id, run_id):
            assert run_id != run.id
            return True

    worker = ApprovalReconciliationService(db_factory, checkpoint_probe=Probe())
    await worker.reconcile_candidates()
    async with db_factory() as s:
        row = await s.get(AgentRun, run.id)
        assert row.status == "SUCCEEDED" and row.event_log_complete
        assert row.execution_owner is None and row.execution_lease_expires_at is None
    assert await retention.archive_batch(db_factory, run.workspace_id, 30) > 0
