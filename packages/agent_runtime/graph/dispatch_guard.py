"""Short-lived dispatch authority for model and read I/O, never action writes."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime

from sqlalchemy import select

from packages.agent_runtime.models import AgentRun
from packages.core.errors.exceptions import AgentHubError
from packages.core.execution_context.dispatch import (
    DispatchFence,
    bind_dispatch_fence,
    current_dispatch_fence,
)

POLL_SECONDS = 0.5
ACTOR_REFRESH_SECONDS = 5.0


async def verify_actor(graph) -> None:
    """A newly granted permission cannot extend the graph's frozen context."""
    refresh = getattr(graph.service, "_authoritative_run_context", None)
    if refresh is None:
        if isinstance(graph.run, AgentRun) and getattr(graph, "execution_owner_token", None):
            raise AgentHubError("RUN_ACTOR_ACCESS_REVOKED", "Missing actor resolver.", 403)
        # Only standalone, unleased policy graphs have no actor resolver.
        return
    actor = graph.context
    current = await refresh(actor, graph.run)
    if (
        current.user_id != actor.user_id
        or current.workspace_id != actor.workspace_id
        or current.execution_origin != actor.execution_origin
        or not actor.permissions.issubset(current.permissions)
        or "agent_run" not in current.permissions
    ):
        raise AgentHubError("RUN_ACTOR_ACCESS_REVOKED", "Run access changed.", 403)


async def _check_owner(graph, token: str) -> None:
    run = graph.run
    async with graph.service.session_factory() as session:
        status = await session.scalar(
            select(AgentRun.status).where(
                AgentRun.workspace_id == run.workspace_id,
                AgentRun.id == run.id,
                AgentRun.execution_owner == token,
                AgentRun.execution_lease_expires_at > datetime.now(UTC),
                AgentRun.status.in_(("RUNNING", "CANCEL_REQUESTED", "CANCELLED")),
            )
        )
    if status in ("CANCEL_REQUESTED", "CANCELLED"):
        raise AgentHubError("RUN_CANCELLED", "The run was cancelled.", 409)
    if status is None:
        raise AgentHubError("RUN_EXECUTION_LEASE_LOST", "Run ownership was lost.", 409)


@dataclass(slots=True, kw_only=True)
class _ReadFence(DispatchFence):
    owner: str

    async def take(self) -> bool:
        # The MCP transport can outlive admission while it waits for a pool slot.
        if not await self.allowed():
            return False
        return self.parent is None or await self.parent.take()


@asynccontextmanager
async def cancellable_dispatch(graph, *, claimed_read: bool = False):
    """Preserve the caller task and outer cancellation while interrupting stalled I/O."""
    await verify_actor(graph)
    owner = getattr(graph, "execution_owner_token", None)
    if not owner or not isinstance(graph.run, AgentRun):
        yield
        return
    await _check_owner(graph, owner)
    parent = current_dispatch_fence()
    if isinstance(parent, _ReadFence) and parent.owner == owner:
        # Parallel reads share the batch's cancellation watcher. The owner
        # and actor checks above still run after every queue admission.
        if not parent.live():
            raise asyncio.CancelledError
        yield
        return
    refusal = None

    async def active() -> bool:
        nonlocal refusal
        if parent is not None and not await parent.allowed():
            return False
        try:
            await verify_actor(graph)
            await _check_owner(graph, owner)
        except AgentHubError as error:
            refusal = error
            return False
        return True

    fence = _ReadFence(
        active=active, stopped=asyncio.Event(), deadline=None, parent=parent, owner=owner
    )
    # Approval execution has a stronger claim-aware fence. Keep its type,
    # identity, and receipt semantics intact at the tool boundary.
    bound = parent if claimed_read else fence

    async def watch(timer: asyncio.Timeout) -> None:
        nonlocal refusal
        failures = 0
        loop = asyncio.get_running_loop()
        refresh_at = loop.time() + ACTOR_REFRESH_SECONDS
        while True:
            await asyncio.sleep(POLL_SECONDS)
            try:
                await _check_owner(graph, owner)
                if loop.time() >= refresh_at:
                    await verify_actor(graph)
                    refresh_at = loop.time() + ACTOR_REFRESH_SECONDS
                failures = 0
                continue
            except AgentHubError as error:
                refusal = error
            except Exception:
                failures += 1
                if failures < 3:
                    continue
                refusal = AgentHubError(
                    "RUN_EXECUTION_LEASE_LOST", "Run ownership cannot be verified.", 409
                )
            fence.stopped.set()
            timer.reschedule(asyncio.get_running_loop().time())
            return

    try:
        async with asyncio.timeout(None) as timer:
            watcher = asyncio.create_task(watch(timer))
            try:
                with bind_dispatch_fence(bound):
                    yield
            finally:
                fence.stopped.set()
                watcher.cancel()
                await asyncio.gather(watcher, return_exceptions=True)
    except (TimeoutError, asyncio.CancelledError):
        # A parent timeout or shutdown must retain its own cancellation.
        if refusal is None or asyncio.current_task().cancelling():
            raise
        raise refusal from None
    if refusal is not None:
        # Some transports consume cancellation while flushing their receipts.
        raise refusal
