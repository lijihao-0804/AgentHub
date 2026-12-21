from __future__ import annotations

from collections.abc import AsyncIterator
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Request, status
from fastapi.responses import StreamingResponse

from apps.api.agent_runtime_dependencies import get_production_agent_run_service
from apps.api.knowledge_dependencies import (
    admit_workspace_run,
    get_agent_run_queue,
    get_agent_run_workspace_context,
)
from apps.api.schemas.agent_runs import (
    AgentRunCreateRequest,
    AgentRunResponse,
    RunStepResponse,
)
from apps.api.schemas.approvals import ApprovalResponse
from packages.agent_runtime.events import AgentEvent
from packages.agent_runtime.queue import AgentRunQueue
from packages.agent_runtime.runtime import AgentRunService
from packages.agent_runtime.sse import sse_frames
from packages.core.errors.exceptions import AgentHubError
from packages.core.execution_context.models import WorkspaceExecutionContext
from packages.core.http.admission import AdmissionLease, InProcessAdmissionController
from packages.observability.runs import safe_step_metadata

router = APIRouter(prefix="/api/v1/workspaces/{workspace_id}", tags=["agent-runs"])


async def _admit_agent_run_request(request: Request) -> AsyncIterator[AdmissionLease | None]:
    """O(1) zero-IO admission guard evaluated BEFORE DB/auth dependencies."""
    controller: InProcessAdmissionController | None = getattr(
        request.app.state, "run_admission_controller", None
    )
    if controller is None:
        yield None
        return
    lease = await controller.acquire()
    try:
        yield lease
    finally:
        if not lease.detached:
            lease.release()


admission_dependency = Depends(_admit_agent_run_request)
run_context_dependency = Depends(admit_workspace_run, scope="request")
context_dependency = Depends(get_agent_run_workspace_context)
agent_run_queue_dependency = Depends(get_agent_run_queue)


def _service(request: Request) -> AgentRunService:
    return get_production_agent_run_service(request)


def _run_response(context: WorkspaceExecutionContext, run: object) -> AgentRunResponse:
    """Project a run for the caller, withholding raw content from readers.

    ``workspace_read`` is what a VIEWER has, and it is the permission this
    endpoint is reached with. It buys the run's identity, status, counters,
    usage and cost -- the same safe surface the M6 observability projection
    exposes -- but not the prompt a user typed or the text the model wrote
    back. Those need ``agent_run``: whoever may run the agent may read what
    was sent to it. No new permission is introduced; the existing boundary is
    simply applied to content it always should have covered.
    """

    response = AgentRunResponse.model_validate(run)
    if "agent_run" in context.permissions:
        return response
    return response.model_copy(update={"input_text": None, "final_output": None})


def _sse_frames(
    stream: AsyncIterator[AgentEvent],
    request: Request,
    *,
    admission_lease: AdmissionLease | None = None,
) -> AsyncIterator[str]:
    frames = sse_frames(stream, heartbeat_seconds=request.app.state.settings.sse_heartbeat_seconds)
    if admission_lease is None:
        return frames

    async def _managed_frames() -> AsyncIterator[str]:
        try:
            async for frame in frames:
                yield frame
        finally:
            admission_lease.release()

    return _managed_frames()


def _approval_service(request: Request):
    service = _service(request)
    if service.approval_service is None:
        raise AgentHubError("DATABASE_NOT_CONFIGURED", "Database access is not configured.", 503)
    return service.approval_service


@router.post(
    "/agent-versions/{agent_version_id}/runs",
    response_model=AgentRunResponse,
    status_code=status.HTTP_201_CREATED,
)
async def create_agent_run(
    workspace_id: UUID,
    agent_version_id: UUID,
    payload: AgentRunCreateRequest,
    request: Request,
    _admission_lease: AdmissionLease | None = admission_dependency,
    context: WorkspaceExecutionContext = run_context_dependency,
) -> AgentRunResponse:
    del workspace_id, _admission_lease
    service = _service(request)
    run = await service.run(
        context,
        agent_version_id=agent_version_id,
        input_text=payload.input_text,
    )
    return _run_response(context, await service.get_run(context, run.run_id))


@router.post(
    "/agent-versions/{agent_version_id}/runs/stream",
    response_class=StreamingResponse,
)
async def stream_agent_run(
    workspace_id: UUID,
    agent_version_id: UUID,
    payload: AgentRunCreateRequest,
    request: Request,
    admission_lease: AdmissionLease | None = admission_dependency,
    context: WorkspaceExecutionContext = run_context_dependency,
    queue: AgentRunQueue = agent_run_queue_dependency,
) -> StreamingResponse:
    del workspace_id
    service = _service(request)
    prepared_run = await service.prepare_stream(
        context, agent_version_id=agent_version_id, input_text=payload.input_text
    )

    if request.app.state.settings.run_execution_in_worker:
        # The run is handed to the worker and this request becomes just another
        # follower of it -- so the response it serves is the same replayable
        # stream a reconnecting client would get, not a privileged one.
        await queue.enqueue(
            workspace_id=UUID(context.workspace_id),
            run_id=prepared_run.id,
            request_id=context.request_id,
        )
        stream = service.attach_stream(context, run_id=prepared_run.id)
    else:
        stream = service.stream(
            context,
            agent_version_id=agent_version_id,
            input_text=payload.input_text,
            prepared_run=prepared_run,
            graceful_disconnect=True,
        )
    if admission_lease is not None:
        admission_lease.detach()
    return StreamingResponse(
        _sse_frames(stream, request, admission_lease=admission_lease),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@router.get(
    "/agent-runs/{run_id}/stream",
    response_class=StreamingResponse,
)
async def follow_agent_run(
    workspace_id: UUID,
    run_id: UUID,
    request: Request,
    after_sequence: int = Query(default=0, ge=0),
    context: WorkspaceExecutionContext = context_dependency,
) -> StreamingResponse:
    """Attach to a run this connection did not start.

    The POST endpoint starts a run; this one follows it. A client that drops
    its connection reconnects here with the last ``sequence`` it saw and
    receives everything it missed from the durable event log before rejoining
    the live stream, so a reload or a network blip costs frames, not the run.
    """

    del workspace_id
    service = _service(request)
    prepared_run = await service.prepare_attach_stream(context, run_id=run_id)
    stream = service.attach_stream(
        context, run_id=run_id, after_sequence=after_sequence, prepared_run=prepared_run
    )
    return StreamingResponse(
        _sse_frames(stream, request),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@router.get("/agent-runs/{run_id}", response_model=AgentRunResponse)
async def get_agent_run(
    workspace_id: UUID,
    run_id: UUID,
    request: Request,
    context: WorkspaceExecutionContext = context_dependency,
) -> AgentRunResponse:
    del workspace_id
    return _run_response(context, await _service(request).get_run(context, run_id))


@router.get("/agent-runs/{run_id}/steps", response_model=list[RunStepResponse])
async def list_agent_run_steps(
    workspace_id: UUID,
    run_id: UUID,
    request: Request,
    context: WorkspaceExecutionContext = context_dependency,
) -> list[RunStepResponse]:
    del workspace_id
    steps = await _service(request).list_steps(context, run_id)
    responses = [RunStepResponse.model_validate(step) for step in steps]
    if "agent_run" in context.permissions:
        return responses
    return [
        step.model_copy(update={"safe_metadata": safe_step_metadata(step.safe_metadata)})
        for step in responses
    ]


@router.get("/agent-runs/{run_id}/approvals", response_model=list[ApprovalResponse])
async def list_agent_run_approvals(
    workspace_id: UUID,
    run_id: UUID,
    request: Request,
    context: WorkspaceExecutionContext = context_dependency,
) -> list[ApprovalResponse]:
    del workspace_id
    approvals = await _approval_service(request).list_for_run(context, run_id)
    return [ApprovalResponse.for_reader(approval, context) for approval in approvals]


@router.post("/agent-runs/{run_id}/cancel", response_model=AgentRunResponse)
async def cancel_agent_run(
    workspace_id: UUID,
    run_id: UUID,
    request: Request,
    context: WorkspaceExecutionContext = context_dependency,
) -> AgentRunResponse:
    del workspace_id
    result = await _service(request).cancel(context, run_id=run_id)
    return _run_response(context, await _service(request).get_run(context, result.run_id))


__all__ = ["router"]
