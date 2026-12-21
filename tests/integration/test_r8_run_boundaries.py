"""A late delivery or continuation must not replace another Run owner's progress."""

from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from sqlalchemy import select

from apps.run_policies import run_policies
from apps.worker.tasks import agent_runs as worker
from packages.agent_runtime.models import AgentRun, AgentRunEvent
from packages.agent_runtime.runtime import AgentRunService
from packages.approvals.models import Approval
from packages.core.errors.exceptions import AgentHubError
from tests.integration.test_approval_resume_and_binding_safety import _seed_approval, _service
from tests.integration.test_hidden_runtime_recovery import seed_run
from tests.integration.test_m4d_streaming_budget import ScriptedStreamGateway, _message_script
from tests.integration.test_m5a_approval_runtime import TEST_DATABASE_URL
from tests.integration.test_m5a_approval_runtime import db_factory as db_factory
from tests.integration.test_m5a_approval_runtime import migrated_database as migrated_database
from tests.integration.test_review_dispatch_authority import _approved_write
from tests.integration.test_review_research_profile_pg import _downgrade_to_viewer

pytestmark = [
    pytest.mark.integration,
    pytest.mark.asyncio,
    pytest.mark.skipif(not TEST_DATABASE_URL, reason="isolated PostgreSQL required"),
]


async def _delivery(factory, run):
    await worker._execute_agent_run(
        None,
        workspace_id=run.workspace_id,
        run_id=run.id,
        request_id="queued",
        session_factory=factory,
    )


async def _take_over(factory, run_id):
    async with factory.begin() as session:
        stored = await session.get(AgentRun, run_id, with_for_update=True)
        stored.execution_owner = "replacement"
        stored.execution_lease_expires_at = datetime.now(UTC) + timedelta(minutes=2)


@pytest.mark.parametrize("mode", ["revoked", "cancelled", "duplicate"])
async def test_worker_rejection_is_replayable_and_cannot_fence_an_owner(db_factory, mode):
    base, run = await seed_run(db_factory)
    if mode == "cancelled":
        async with db_factory.begin() as session:
            stored = await session.get(AgentRun, run.id)
            stored.status = "CANCEL_REQUESTED"
    else:
        await _downgrade_to_viewer(db_factory, base)
        if mode == "duplicate":
            await _take_over(db_factory, run.id)
    await _delivery(db_factory, run)
    await _delivery(db_factory, run)
    async with db_factory() as session:
        stored = await session.get(AgentRun, run.id)
        events = list(
            await session.scalars(select(AgentRunEvent).where(AgentRunEvent.agent_run_id == run.id))
        )
        if mode == "duplicate":
            assert stored.status == "RUNNING" and stored.execution_owner == "replacement"
            assert not events
            return
        assert stored.status == ("CANCELLED" if mode == "cancelled" else "NEEDS_ATTENTION")
        assert len(events) == 1
        assert events[0].event_type == ("run.cancelled" if mode == "cancelled" else "run.failed")
        assert events[0].payload["status"] == stored.status
        if mode == "revoked":
            assert events[0].payload["failure_code"] == "RUN_ACTOR_ACCESS_REVOKED"


async def test_queued_stream_checks_frozen_publication_before_model(db_factory, monkeypatch):
    base, run = await seed_run(db_factory)
    async with db_factory.begin() as session:
        stored = await session.get(AgentRun, run.id)
        stored.effective_wiki_publications = [
            {
                "knowledge_base_id": str(uuid4()),
                "wiki_publication_id": str(uuid4()),
                "publication_hash": "a" * 64,
            }
        ]
    gateway = ScriptedStreamGateway([_message_script("unexpected")])
    service = AgentRunService(db_factory, model_gateway_factory=lambda _: gateway, **run_policies())
    monkeypatch.setattr(worker, "_build_service", lambda *_: service)
    await _delivery(db_factory, run)
    async with db_factory() as session:
        stored = await session.get(AgentRun, run.id)
        assert (stored.status, stored.failure_code) == (
            "NEEDS_ATTENTION",
            "WIKI_PUBLICATION_UNAVAILABLE",
        )
    assert not gateway.requests


async def test_foreign_delivery_cannot_destroy_active_wait(db_factory):
    context, service, _, run_id, approval_id = await _approved_write(db_factory)
    with pytest.raises(AgentHubError) as error:
        await service.resume(context, run_id=run_id, approval_id=uuid4())
    assert error.value.code == "APPROVAL_RESUME_MISMATCH"
    async with db_factory() as session:
        run = await session.get(AgentRun, run_id)
        assert (run.status, run.waiting_approval_id) == ("WAITING_APPROVAL", approval_id)
    result = await service.resume(context, run_id=run_id, approval_id=approval_id)
    assert result.status == "SUCCEEDED"


@pytest.mark.parametrize("point", ["transition", "failure", "expired"])
async def test_lease_replacement_during_approval_checks(db_factory, monkeypatch, point):
    ctx, service, _, run_id, approval_id = await _approved_write(db_factory)
    original = service._validate_resume_checkpoint

    async def change_owner(*args, **kwargs):
        result = await original(*args, **kwargs)
        if point == "expired":
            async with db_factory.begin() as session:
                stored = await session.get(AgentRun, run_id, with_for_update=True)
                stored.execution_lease_expires_at = datetime.now(UTC) - timedelta(seconds=1)
        else:
            await _take_over(db_factory, run_id)
        if point == "failure":
            return "APPROVAL_CHECKPOINT_INVALID", None
        return result

    monkeypatch.setattr(service, "_validate_resume_checkpoint", change_owner)
    if point == "failure":
        with pytest.raises(AgentHubError, match="checkpoint is invalid"):
            await service.resume(ctx, run_id=run_id, approval_id=approval_id)
    else:
        await service.resume(ctx, run_id=run_id, approval_id=approval_id)
    async with db_factory() as session:
        row = await session.get(AgentRun, run_id)
        approval = await session.get(Approval, approval_id)
        assert row.execution_owner == (None if point == "expired" else "replacement")
        assert row.status == "WAITING_APPROVAL" and row.waiting_approval_id == approval_id
        assert row.failure_code is None and approval.execution_status == "NOT_STARTED"


async def test_late_interrupt_cannot_publish_over_new_owner(db_factory, monkeypatch):
    base, gateway = await _seed_approval(db_factory)
    service = _service(db_factory, gateway)
    original = service._waiting_result

    async def interrupt(context, run, **kwargs):
        await _take_over(db_factory, run.id)
        return await original(context, run, **kwargs)

    monkeypatch.setattr(service, "_waiting_result", interrupt)
    result = await service.run(
        base["context"], agent_version_id=base["version"].id, input_text="create a ticket"
    )
    async with db_factory() as session:
        row = await session.get(AgentRun, result.run_id)
        assert row.execution_owner == "replacement"
        assert row.status == "RUNNING" and row.waiting_approval_id is None
