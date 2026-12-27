from __future__ import annotations

from uuid import UUID

from fastapi import APIRouter, Depends, Query, Request, Response, status
from fastapi.responses import StreamingResponse

from apps.api.agent_runtime_dependencies import get_production_agent_run_service
from apps.api.knowledge_dependencies import (
    get_agent_run_queue,
    get_agent_run_workspace_context,
)
from apps.api.run_stream_response import RunStreamResponse, run_admission
from apps.api.schemas.threads import (
    ThreadCreateRequest,
    ThreadListItem,
    ThreadPatchRequest,
    ThreadResponse,
    ThreadTurnCreateRequest,
    ThreadTurnDetailResponse,
    ThreadTurnSubmitResponse,
)
from packages.agent_runtime.queue import AgentRunQueue
from packages.core.errors.exceptions import AgentHubError
from packages.core.execution_context.models import WorkspaceExecutionContext
from packages.evaluation.thread_adapter import ThreadProtection
from packages.threads.service import PreparedTurnRun, ThreadService

PREFIX = "/api/v1/workspaces/{workspace_id}"

router = APIRouter(prefix=PREFIX, tags=["threads"])
context_dependency = Depends(get_agent_run_workspace_context)
agent_run_queue_dependency = Depends(get_agent_run_queue)
agent_id_query = Query(default=None)
# How each application page finds its own threads. Omitted means every thread
# in the workspace, which is what the plain Agents view wants.
kind_query = Query(default=None, max_length=32)
limit_query = Query(default=50, ge=1, le=200)
offset_query = Query(default=0, ge=0)


def _service(request: Request) -> ThreadService:
    run_service = get_production_agent_run_service(request)
    return ThreadService(
        run_service.session_factory, run_service=run_service, thread_protection=ThreadProtection()
    )


def _stream_mode(prepared_run: PreparedTurnRun) -> str:
    """Choose replay or execution from the Turn service's dispatch decision."""

    return "execute" if prepared_run.run is not None else "attach"


@router.post(
    "/agents/{agent_id}/threads",
    response_model=ThreadResponse,
    status_code=status.HTTP_201_CREATED,
)
async def create_thread(
    workspace_id: UUID,
    agent_id: UUID,
    payload: ThreadCreateRequest,
    request: Request,
    context: WorkspaceExecutionContext = context_dependency,
) -> ThreadResponse:
    del workspace_id
    thread = await _service(request).create_thread(
        context, agent_id=agent_id, title=payload.title, kind=payload.kind
    )
    return ThreadResponse.model_validate(thread)


@router.get("/threads", response_model=list[ThreadListItem], response_model_exclude_none=True)
async def list_threads(
    workspace_id: UUID,
    request: Request,
    agent_id: UUID | None = agent_id_query,
    kind: str | None = kind_query,
    limit: int = limit_query,
    offset: int = offset_query,
    include_turn_count: bool = False,
    context: WorkspaceExecutionContext = context_dependency,
) -> list[ThreadListItem]:
    del workspace_id
    threads = await _service(request).list_threads(
        context,
        agent_id=agent_id,
        kind=kind,
        limit=limit,
        offset=offset,
        include_turn_count=include_turn_count,
    )
    return [ThreadListItem.model_validate(thread) for thread in threads]


@router.get("/threads/{thread_id}", response_model=ThreadResponse)
async def get_thread(
    workspace_id: UUID,
    thread_id: UUID,
    request: Request,
    context: WorkspaceExecutionContext = context_dependency,
) -> ThreadResponse:
    del workspace_id
    return ThreadResponse.model_validate(await _service(request).get_thread(context, thread_id))


@router.patch("/threads/{thread_id}", response_model=ThreadResponse)
async def patch_thread(
    workspace_id: UUID,
    thread_id: UUID,
    payload: ThreadPatchRequest,
    request: Request,
    context: WorkspaceExecutionContext = context_dependency,
) -> ThreadResponse:
    del workspace_id
    thread = await _service(request).update_thread(context, thread_id, title=payload.title)
    return ThreadResponse.model_validate(thread)


@router.delete("/threads/{thread_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_thread(
    workspace_id: UUID,
    thread_id: UUID,
    request: Request,
    context: WorkspaceExecutionContext = context_dependency,
) -> Response:
    del workspace_id
    await _service(request).delete_thread(context, thread_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get(
    "/threads/{thread_id}/turns",
    response_model=list[ThreadTurnDetailResponse],
    response_model_exclude_unset=True,
)
async def list_turns(
    workspace_id: UUID,
    thread_id: UUID,
    request: Request,
    context: WorkspaceExecutionContext = context_dependency,
) -> list[ThreadTurnDetailResponse]:
    del workspace_id
    rows = await _service(request).turn_summaries(context, thread_id)
    # Same content boundary as the runs endpoint's `_run_response`: a caller
    # without `agent_run` (a workspace VIEWER) gets identity, status and
    # counters, never the prompt that was sent or the text the model wrote.
    may_read_content = "agent_run" in context.permissions
    return [
        ThreadTurnDetailResponse(
            id=turn.id,
            thread_id=turn.thread_id,
            sequence=turn.sequence,
            user_input=turn.user_input if may_read_content else None,
            agent_run_id=turn.agent_run_id,
            agent_version_id=run.agent_version_id if run is not None else None,
            created_at=turn.created_at,
            status=run.status if run is not None else None,
            final_output=run.final_output if run is not None and may_read_content else None,
            failure_code=run.failure_code if run is not None else None,
            ticket_requests=receipts,
        )
        for turn, run, receipts in rows
    ]


@router.post(
    "/threads/{thread_id}/turns",
    dependencies=[run_admission],
    response_model=ThreadTurnSubmitResponse,
    status_code=status.HTTP_201_CREATED,
)
async def submit_turn(
    workspace_id: UUID,
    thread_id: UUID,
    payload: ThreadTurnCreateRequest,
    request: Request,
    context: WorkspaceExecutionContext = context_dependency,
) -> ThreadTurnSubmitResponse:
    del workspace_id
    if getattr(payload, "research_profile", None):
        context = context.model_copy(update={"research_profile": payload.research_profile})
    submitted = await _service(request).submit_turn(
        context,
        thread_id,
        user_input=payload.input_text,
        client_token=payload.client_token,
    )
    return ThreadTurnSubmitResponse(
        turn=submitted.turn,
        run_id=submitted.run_id,
        agent_version_id=submitted.agent_version_id,
        reused=submitted.reused,
    )


@router.post(
    "/threads/{thread_id}/turns/stream",
    dependencies=[run_admission],
    response_class=StreamingResponse,
)
async def stream_turn(
    workspace_id: UUID,
    thread_id: UUID,
    payload: ThreadTurnCreateRequest,
    request: Request,
    context: WorkspaceExecutionContext = context_dependency,
    queue: AgentRunQueue = agent_run_queue_dependency,
) -> StreamingResponse:
    """Submit a turn and stream the run that answers it.

    The run itself goes down the existing streaming path unchanged; the only
    addition is recording the turn first and linking the run to it, so a
    reader of the thread can still open ``Run #xxx``.
    """

    del workspace_id
    if getattr(payload, "research_profile", None):
        context = context.model_copy(update={"research_profile": payload.research_profile})
    service = _service(request)
    run_service = get_production_agent_run_service(request)
    _, agent_version_id = await service.resolve_agent_version(context, thread_id)
    turn, new_run = await service.open_submission(
        context,
        thread_id,
        user_input=payload.input_text,
        client_token=payload.client_token,
        agent_version_id=agent_version_id,
    )
    if new_run is not None:
        prepared_run = PreparedTurnRun(turn, new_run.id, new_run, reused=False)
    else:
        prepared_run = await service.ensure_stream_run(
            context,
            thread_id=thread_id,
            agent_version_id=agent_version_id,
            turn=turn,
        )
    # The service returns a Run only when it is a newly prepared Run or a
    # RUNNING Run with no owner, the two safe states for dispatch. Every other
    # existing Run is followed so an owner is never bypassed.
    on_unstarted = None
    if _stream_mode(prepared_run) == "attach":
        stream = run_service.attach_stream(context, run_id=prepared_run.run_id)
    elif request.app.state.settings.run_execution_in_worker:
        try:
            await queue.enqueue(
                workspace_id=UUID(context.workspace_id),
                run_id=prepared_run.run_id,
                request_id=context.request_id,
            )
        except AgentHubError:
            raise
        except Exception as error:
            # An enqueue acknowledgement may be lost after the broker accepted
            # the message. Keep the unowned RUNNING row dispatchable and let the
            # worker's lease resolve either possible delivery.
            raise AgentHubError(
                "RUN_DISPATCH_UNAVAILABLE",
                "The run could not be queued.",
                503,
            ) from error
        stream = run_service.attach_stream(context, run_id=prepared_run.run_id)
    else:
        assert prepared_run.run is not None
        stream = run_service.stream(
            context,
            agent_version_id=prepared_run.run.agent_version_id,
            input_text=turn.user_input,
            prepared_run=prepared_run.run,
            graceful_disconnect=True,
        )

        async def on_unstarted() -> None:
            await run_service.close_unstarted_stream(context, run_id=prepared_run.run_id)

    return RunStreamResponse(
        stream,
        request,
        on_unstarted=on_unstarted,
        headers={
            # The run id before the first frame, so the UI can offer
            # `View Run` while the answer is still streaming.
            "X-AgentHub-Run-Id": str(prepared_run.run_id),
            "X-AgentHub-Turn-Id": str(turn.id),
        },
    )


__all__ = ["router"]
