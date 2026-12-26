"""Subject-scoped run status, replay and cancellation for Coach."""

import re
from contextlib import aclosing
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Query, Request, Response
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import Row

from apps.api.coach_revocation import CoachStreamResponse, pin_delivery
from apps.api.coach_runtime import get_coach_runtime
from apps.api.coach_turns import EMPTY_RESPONSE, coach_events, empty_completion, require_coach_run
from apps.api.dependencies import get_db_session_factory
from apps.api.routes.coach import Access, binding_keys
from packages.agent_runtime.interactive import project_interactive
from packages.agent_runtime.models import AgentRun
from packages.agent_templates.teaching import TeachingView, public_example
from packages.core.errors.exceptions import AgentHubError
from packages.core.interactive import PRESENTATION_STATUSES, PresentationStatus
from packages.core.presentation import MAX_CODE_LINES, is_presentation_kind_v1, parse_code_label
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


# Body text cannot create or redirect an annotation. An explicit contradictory
# verdict or root location can veto a stale or inaccurate model marker.
_LOCATION = re.compile(
    r"(?m)^[ \t>*#\x60_-]*(?:根因行?|错误定位|定位)[ \t*\x60]*[:：=][ \t*\x60]*"
    r"第?[ \t]*([0-9]{1,9})[ \t]*行"
)
_CORRECT = re.compile(r"(?m)^[ \t>*#\x60_-]*结论[ \t*\x60]*[:：=][ \t*\x60]*(?:代码)?正确")


def _consistent_location(text: str, line: int) -> bool:
    return not _CORRECT.search(text) and all(
        int(match[1]) == line for match in _LOCATION.finditer(text)
    )


class CodeAnnotation(BaseModel):
    """Static source location only. No source text, patch or execution claim."""

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    v: int = Field(ge=1, le=1)
    line: int = Field(ge=1, le=MAX_CODE_LINES)
    category: Literal["boundary", "logic", "implementation", "complexity", "syntax"]


class CoachRunStatusResponse(CoachRunResponse):
    interactive_view: dict | None = None
    presentation_status: PresentationStatus | None = None
    teaching_view: TeachingView | None = None
    code_annotation: CodeAnnotation | None = None


def _project(run: AgentRun | Row) -> CoachRunResponse:
    response = CoachRunResponse.model_validate(run, from_attributes=True)
    if empty_completion(response.status, response.final_output):
        response.status = "FAILED"
        response.failure_code = EMPTY_RESPONSE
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
    status_only: bool = False,
) -> AgentRun | Row:
    factory = get_db_session_factory(request)
    thread_id = await CoachBindings(factory).require(
        access.context, **binding_keys(access, conversation_id)
    )
    # Attach and cancellation need the full prepared Run, never a step lookup.
    run = await require_coach_run(
        factory,
        access.context,
        thread_id=thread_id,
        agent_id=access.agent_id,
        run_id=run_id,
        status_only=status_only,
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
    pin_delivery(
        request,
        access,
        conversation_id,
        thread_id,
        run_id=run_id,
        turn_id=getattr(run, "thread_turn_id", None),
        version_id=run.agent_version_id,
    )
    return run


@router.get(_RUN, response_model_exclude_unset=True)
async def get_coach_run(
    conversation_id: UUID, run_id: UUID, request: Request, access: Access, http_response: Response
) -> CoachRunStatusResponse:
    http_response.headers["Cache-Control"] = "no-store"
    run = await _owned_run(request, access, conversation_id, run_id, status_only=True)
    response = CoachRunStatusResponse(**_project(run).model_dump())
    if (
        response.status == "SUCCEEDED"
        and response.tool_call_count == 0
        and response.final_output is not None
    ):
        label = getattr(run, "presentation_kind", None)
        if parsed := parse_code_label(label):
            category, line = parsed
            if _consistent_location(response.final_output, line):
                response.code_annotation = CodeAnnotation(v=1, line=line, category=category)
        elif is_presentation_kind_v1(label):
            response.teaching_view = public_example(label)
        elif label is None:
            view = project_interactive(getattr(run, "interactive_view", None))
            if view:
                response.interactive_view = view
            outcome = getattr(run, "presentation_status", None)
            if outcome in PRESENTATION_STATUSES:
                # A receipt alone cannot authorize a view or prove delivery.
                response.presentation_status = (
                    "invalid" if outcome == "delivered" and not view else outcome
                )
    return response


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
        nonlocal run
        run = await _owned_run(request, access, conversation_id, run_id, expected=run)

    async def events():
        # The run may have reached a terminal state while headers were queued.
        # Project against the checked snapshot, not the earlier RUNNING row.
        async with aclosing(coach_events(stream, run, after_sequence)) as source:
            async for event in source:
                yield event

    return CoachStreamResponse(request, run.thread_id, events(), check_binding)


@router.post(_RUN + "/cancel")
async def cancel_coach_run(
    conversation_id: UUID, run_id: UUID, request: Request, access: Access, http_response: Response
) -> CoachRunResponse:
    http_response.headers["Cache-Control"] = "no-store"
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
