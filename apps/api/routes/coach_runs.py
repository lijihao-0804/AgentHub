"""Subject-scoped run status, replay and cancellation for Coach."""

from uuid import UUID

from fastapi import APIRouter, Query, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel

from apps.api.coach_revocation import CoachStreamResponse
from apps.api.coach_runtime import get_coach_runtime
from apps.api.coach_turns import coach_events, require_coach_run
from apps.api.dependencies import get_db_session_factory
from apps.api.routes.coach import Access, binding_keys
from packages.agent_runtime.models import AgentRun
from packages.core.errors.exceptions import AgentHubError
from packages.threads.coach_binding import CoachBindings

router = APIRouter(prefix="/api/v1/coach/conversations", tags=["coach"])
_RUN = "/{conversation_id}/runs/{run_id}"


class CoachRunResponse(BaseModel):
    id: UUID
    status: str
    agent_version_id: UUID
    thread_id: UUID
    total_tokens: int | None
    total_input_tokens: int | None
    total_output_tokens: int | None
    model_step_count: int
    tool_call_count: int
    final_output: str | None
    failure_code: str | None


def _project(run: AgentRun) -> CoachRunResponse:
    response = CoachRunResponse.model_validate(run, from_attributes=True)
    if response.status != "SUCCEEDED":
        response.final_output = None
    return response


async def _owned_run(
    request: Request,
    access: Access,
    conversation_id: UUID,
    run_id: UUID,
    *,
    expected: AgentRun | None = None,
) -> AgentRun:
    factory = get_db_session_factory(request)
    thread_id = await CoachBindings(factory).require(
        access.context, **binding_keys(access, conversation_id)
    )
    run = await require_coach_run(
        factory, access.context, thread_id=thread_id, agent_id=access.agent_id, run_id=run_id
    )
    if (
        run.id != run_id
        or run.thread_id != thread_id
        or (
            expected is not None
            and (
                run.thread_id != expected.thread_id
                or run.thread_turn_id != expected.thread_turn_id
                or run.agent_version_id != expected.agent_version_id
            )
        )
    ):
        raise AgentHubError("AGENT_RUN_NOT_FOUND", "The agent run was not found.", 404)
    return run


@router.get(_RUN)
async def get_coach_run(
    conversation_id: UUID, run_id: UUID, request: Request, access: Access
) -> CoachRunResponse:
    return _project(await _owned_run(request, access, conversation_id, run_id))


@router.get(_RUN + "/stream", response_class=StreamingResponse)
async def follow_coach_run(
    conversation_id: UUID,
    run_id: UUID,
    request: Request,
    access: Access,
    after_sequence: int = Query(default=0, ge=0, le=2**31 - 1),
) -> StreamingResponse:
    run = await _owned_run(request, access, conversation_id, run_id)
    stream = get_coach_runtime(request).attach_stream(
        access.context, run_id=run_id, after_sequence=after_sequence, prepared_run=run
    )

    async def check_binding() -> None:
        await _owned_run(request, access, conversation_id, run_id, expected=run)

    return CoachStreamResponse(
        request, run.thread_id, coach_events(stream, run, after_sequence), check_binding
    )


@router.post(_RUN + "/cancel")
async def cancel_coach_run(
    conversation_id: UUID, run_id: UUID, request: Request, access: Access
) -> CoachRunResponse:
    run = await _owned_run(request, access, conversation_id, run_id)
    if run.status not in {"RUNNING", "WAITING_APPROVAL", "CANCEL_REQUESTED"}:
        return _project(run)
    runtime = get_coach_runtime(request)
    if run.status != "CANCEL_REQUESTED":
        await runtime.cancel(access.context, run_id=run_id)
        run = await _owned_run(request, access, conversation_id, run_id, expected=run)
    if run.status == "CANCEL_REQUESTED" and run.execution_owner is None:
        # A lost initial connection may have left no producer to finish the
        # request. The runtime lease fences a racing producer and unknown work.
        await runtime.close_unstarted_stream(access.context, run_id=run_id)
        run = await _owned_run(request, access, conversation_id, run_id, expected=run)
    return _project(run)
