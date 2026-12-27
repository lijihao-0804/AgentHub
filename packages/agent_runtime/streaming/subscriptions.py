"""A positive last-leave witness for reconnectable, standalone Run streams.

Only the creating route can enable this guard. Sequence zero is reserved for
the admission guard; graph steps still start at one. The Run lock serializes
changes to its subscriber count with the final cancellation decision. A dead
subscriber process leaves a positive count, never evidence of abandonment.
"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from hashlib import sha256
from uuid import uuid4

from sqlalchemy import select

from packages.agent_runtime.models import AgentRun, RunStep
from packages.agent_runtime.run_transitions import owns_execution

_MARKER = "sse_grace_v1"
_POLL_SECONDS = 2.0


@dataclass(frozen=True)
class IdleProof:
    owner: str
    generation: str


def admission_guard(run: AgentRun) -> RunStep:
    return RunStep(
        workspace_id=run.workspace_id,
        agent_run_id=run.id,
        sequence_number=0,
        kind="GUARD",
        status="SUCCEEDED",
        safe_metadata={_MARKER: {"active": 0, "idle": None, "producer": None}},
    )


def _eligible(run) -> bool:
    return (
        isinstance(run, AgentRun)
        and run.thread_id is None
        and run.is_evaluation is False
        and run.status == "RUNNING"
    )


def _guard(workspace_id, run_id):
    return select(RunStep).where(
        RunStep.workspace_id == workspace_id,
        RunStep.agent_run_id == run_id,
        RunStep.sequence_number == 0,
        RunStep.kind == "GUARD",
        RunStep.status == "SUCCEEDED",
    )


def _owner_marker(owner: str) -> str:
    return sha256(owner.encode("utf-8")).hexdigest()


def _state(step):
    if step is None or not isinstance(step.safe_metadata, dict):
        return None
    data = step.safe_metadata.get(_MARKER)
    if not isinstance(data, dict) or set(data) != {"active", "idle", "producer"}:
        return None
    if type(data["active"]) is not int or data["active"] < 0:
        return None
    if data["idle"] is not None and (
        data["active"] or not isinstance(data["idle"], str) or len(data["idle"]) != 32
    ):
        return None
    return data


async def confirmed_locked(session, run: AgentRun, proof: IdleProof) -> bool:
    """Caller holds the Run lock and must not release it before request_cancel."""
    if not _eligible(run) or run.waiting_approval_id or run.resume_pending:
        return False
    data = _state(await session.scalar(_guard(run.workspace_id, run.id)))
    return bool(
        data
        and data["active"] == 0
        and data["idle"]
        and data["idle"] == proof.generation
        and data["producer"] == _owner_marker(proof.owner)
        and owns_execution(run, proof.owner, datetime.now(UTC))
    )


async def _locked_run(session, workspace_id, run_id):
    return await session.scalar(
        select(AgentRun)
        .where(AgentRun.workspace_id == workspace_id, AgentRun.id == run_id)
        .with_for_update()
    )


async def _change(factory, workspace_id, run_id, *, joining: bool):
    async with factory() as session:
        run = await _locked_run(session, workspace_id, run_id)
        if not _eligible(run):
            return None
        step = await session.scalar(_guard(workspace_id, run_id))
        data = _state(step)
        if data is None or (not joining and data["active"] == 0):
            return None
        count = data["active"] + (1 if joining else -1)
        idle = uuid4().hex if count == 0 else None
        step.safe_metadata = {_MARKER: {**data, "active": count, "idle": idle}}
        await session.commit()
        return True if joining else idle


@asynccontextmanager
async def subscription(service, run, *, public_follow: bool = False):
    """Enroll HTTP followers before replay, even on a replica lacking Redis."""
    bus = getattr(service, "event_wakeup", None)
    if not _eligible(run) or (bus is None and not public_follow):
        yield
        return
    factory = service.session_factory
    workspace_id, run_id = run.workspace_id, run.id
    joined = await _change(factory, workspace_id, run_id, joining=True)
    try:
        yield
    finally:
        if joined:
            # Never retry a decrement with an ambiguous commit. Any participant
            # that disappears before this point prevents automatic cancellation.
            try:
                idle = await _change(factory, workspace_id, run_id, joining=False)
                publish = getattr(bus, "record_idle", None)
                if idle and publish is not None:
                    await publish(workspace_id, run_id, idle)
            except Exception:
                pass


async def _watch(service, context, run, owner):
    bus = service.event_wakeup
    grace = service.stream_grace_seconds
    while True:
        await asyncio.sleep(_POLL_SECONDS)
        try:
            generation = await bus.read_idle(run.workspace_id, run.id)
            if generation is None:
                continue
            # Time the complete grace interval locally. Never infer idleness
            # from TTL, missing keys, subscriber loss, or a wall-clock jump.
            await asyncio.sleep(grace)
            if await bus.read_idle(run.workspace_id, run.id) != generation:
                continue
        except Exception:
            # After an outage, start a fresh grace interval.
            continue
        result = await service.cancel(
            context, run_id=run.id, idle_proof=IdleProof(owner, generation)
        )
        if result.status != "RUNNING":
            return


async def _bind_producer(factory, run, owner) -> bool:
    # A Worker may start after its HTTP client left. Bind that evidence
    # to one producer only, never to an approval resumer.
    async with factory() as session:
        if await session.scalar(_guard(run.workspace_id, run.id)) is None:
            return False
    async with factory() as session:
        current = await _locked_run(session, run.workspace_id, run.id)
        if not _eligible(current) or not owns_execution(current, owner, datetime.now(UTC)):
            return False
        step = await session.scalar(_guard(run.workspace_id, run.id))
        data = _state(step)
        if data is None or data["producer"] is not None:
            return False
        step.safe_metadata = {_MARKER: {**data, "producer": _owner_marker(owner)}}
        await session.commit()
        return True


@asynccontextmanager
async def monitor(service, context, run, owner):
    """Only the leased producer watches. Workers need no HTTP connection."""
    bus = getattr(service, "event_wakeup", None)
    if not _eligible(run) or not callable(getattr(bus, "read_idle", None)):
        yield
        return
    try:
        armed = await _bind_producer(service.session_factory, run, owner)
    except Exception:
        # Failure to establish ownership disables reclamation, not execution.
        armed = False
    if not armed:
        yield
        return
    task = asyncio.create_task(_watch(service, context, run, owner))
    try:
        yield
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
