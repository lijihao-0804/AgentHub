"""Server-to-server teaching integration. A browser never chooses a platform actor."""

from collections.abc import AsyncIterator
from dataclasses import replace
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Request, Response
from fastapi.responses import StreamingResponse
from pydantic import BaseModel

from apps.api.coach_auth import CoachAccess, coach_access
from apps.api.coach_feedback import feedback_task, selection_material
from apps.api.coach_grant import verify_learning
from apps.api.coach_input import CoachTurn
from apps.api.coach_intent import parse_command
from apps.api.coach_lesson import lesson_task, profile_task
from apps.api.coach_material import contains_full_source, project_hidden_name, render_material
from apps.api.coach_practice import plan_practice
from apps.api.coach_presentation import (
    concise_reply,
    plan_presentation,
    prefer_balanced_text,
    prefer_immediate_text,
    requires_deep_answer,
)
from apps.api.coach_privacy import check_private_input
from apps.api.coach_proposal import ProposalRequest, ProposalResponse, make_proposal
from apps.api.coach_repository import Clarification, Recommendation, read_snapshot, recommend
from apps.api.coach_revocation import pin_delivery, revoke_subscribers
from apps.api.coach_runtime import get_coach_runtime
from apps.api.coach_turns import coach_threads, submit_coach_turn
from apps.api.coach_verification import add_answer_evidence, exact_answer_task
from apps.api.coach_version import require_coach_version
from apps.api.dependencies import get_db_session_factory
from apps.api.run_stream_response import run_admission
from packages.agent_runtime.coach_scope import active_coach_runs
from packages.agent_runtime.context_budget import ContextBudgetPolicy
from packages.control_plane.rbac import WORKSPACE_READ
from packages.core.canonical.json_hash import canonical_json_hash
from packages.core.config.settings import Settings
from packages.core.errors.exceptions import AgentHubError
from packages.core.project_material import (
    interview_evidence,
    parse_material,
    selection_data,
    selection_task,
)
from packages.core.workspace_rls import workspace_scope
from packages.threads.coach_binding import CoachBindings
from packages.threads.coach_requests import reserve_request

router = APIRouter(prefix="/api/v1/coach/conversations", tags=["coach"])


class Conversation(BaseModel):
    conversation_id: UUID
    thread_id: UUID


async def scoped_access(
    request: Request,
    access: Annotated[CoachAccess, Depends(coach_access)],
) -> AsyncIterator[CoachAccess]:
    context = access.context
    # A token introduced after generic API startup must not enable Coach
    # without its dedicated delivery boundary.
    if getattr(request.app.state, "dedicated_coach", None) is False:
        raise AgentHubError("COACH_NOT_CONFIGURED", "Coach is unavailable.", 503)
    if context.execution_origin != "API" or "agent_run" not in context.permissions:
        raise AgentHubError("FORBIDDEN", "Coach access denied.", 403)
    # The service member may also publish versions or approve actions. Only
    # execution and the read used by attach_stream belong in a Coach request.
    context = context.model_copy(
        update={"permissions": context.permissions & {"agent_run", WORKSPACE_READ}}
    )
    # A scalar FastAPI query parameter otherwise silently uses the last cursor.
    if (
        request.method == "GET"
        and request.scope["path"].endswith("/stream")
        and len(request.query_params.getlist("after_sequence")) > 1
    ):
        raise AgentHubError("VALIDATION_ERROR", "Request validation failed.", 422)
    with workspace_scope(context):
        try:
            yield replace(access, context=context)
        except AgentHubError as exc:
            if exc.status_code < 500:
                raise
            # The common handler forwards domain messages and headers verbatim.
            raise AgentHubError(
                "COACH_UNAVAILABLE", "Coach is unavailable.", exc.status_code
            ) from None


Access = Annotated[CoachAccess, Depends(scoped_access, scope="request")]


def binding_keys(access: CoachAccess, conversation_id: UUID) -> dict[str, UUID]:
    return {
        "subject_id": access.subject_id,
        "agent_id": access.agent_id,
        "conversation_id": conversation_id,
    }


@router.put("/{conversation_id}")
async def open_conversation(
    conversation_id: UUID, request: Request, access: Access
) -> Conversation:
    factory = get_db_session_factory(request)
    connections = getattr(request.app.state, "coach_connections", None)
    if connections is not None:
        connections.prepare()
    bindings = CoachBindings(factory)
    keys = binding_keys(access, conversation_id)
    # Reserve before creation. The stored thread id also recovers a lost
    # create response without creating a second history or changing owners.
    thread_id = await bindings.reserve(access.context, **keys)
    await coach_threads(factory).create_thread(
        access.context, agent_id=access.agent_id, thread_id=thread_id, title="Learning session"
    )
    await bindings.require(access.context, **keys)
    pin_delivery(request, access, conversation_id, thread_id)
    return Conversation(conversation_id=conversation_id, thread_id=thread_id)


@router.delete("/{conversation_id}", status_code=204, response_class=Response)
async def revoke_conversation(conversation_id: UUID, request: Request, access: Access) -> Response:
    """Deny future access, retaining the non-reusable binding and audit evidence."""
    thread_id = await CoachBindings(get_db_session_factory(request)).revoke(
        access.context, **binding_keys(access, conversation_id)
    )
    revoke_subscribers(request, thread_id)
    for run_id in await active_coach_runs(
        get_db_session_factory(request),
        access.context,
        thread_id=thread_id,
        agent_id=access.agent_id,
    ):
        await get_coach_runtime(request).cancel(access.context, run_id=run_id)
    return Response(status_code=204)


@router.post("/{conversation_id}/repository-choice")
async def choose_repository(
    conversation_id: UUID, request: Request, response: Response, access: Access
) -> Recommendation | Clarification:
    """Rank a single anonymous snapshot without a Run, history write or repository access."""
    snapshot = await read_snapshot(request)
    factory = get_db_session_factory(request)
    bindings = CoachBindings(factory)
    keys = binding_keys(access, conversation_id)
    thread_id = await bindings.require(access.context, **keys)
    thread, version_id = await coach_threads(factory).resolve_agent_version(
        access.context, thread_id
    )
    if thread.agent_id != access.agent_id or str(thread.created_by) != access.context.user_id:
        raise AgentHubError("THREAD_NOT_FOUND", "The thread was not found.", 404)
    spec = await require_coach_version(factory, access, version_id)
    advice = recommend(snapshot, ContextBudgetPolicy.from_frozen_spec(spec))
    await bindings.require(access.context, **keys)
    snapshot.check_current()
    pin_delivery(request, access, conversation_id, thread_id)
    response.headers["Cache-Control"] = "no-store"
    return advice


@router.post("/{conversation_id}/proposals")
async def propose_action(
    conversation_id: UUID, payload: ProposalRequest, request: Request, access: Access
) -> ProposalResponse:
    """Return a typed suggestion. Only the site can create, confirm or execute an action."""
    factory = get_db_session_factory(request)
    bindings = CoachBindings(factory)
    keys = binding_keys(access, conversation_id)
    thread_id = await bindings.require(access.context, **keys)
    check_private_input(payload.input_text, {})
    tool_name, arguments = parse_command(payload.input_text)
    proposal = make_proposal(
        thread_id=thread_id,
        client_token=payload.client_token,
        tool_name=tool_name,
        arguments=arguments,
    )
    thread, version_id = await coach_threads(factory).resolve_agent_version(
        access.context, thread_id
    )
    if thread.agent_id != access.agent_id or str(thread.created_by) != access.context.user_id:
        raise AgentHubError("THREAD_NOT_FOUND", "The thread was not found.", 404)
    await require_coach_version(factory, access, version_id)
    # Namespace the payload, not the key. The same site request cannot authorize
    # both a proposal and a charged model turn, even after a transport retry.
    await reserve_request(
        factory,
        access.context,
        thread_id=thread_id,
        client_token=payload.client_token,
        digest=canonical_json_hash(
            {
                "contract": "coach-proposal-v1",
                "input_text": payload.input_text,
                "tool_name": tool_name,
                "arguments": arguments,
            }
        ),
    )
    await bindings.require(access.context, **keys)
    pin_delivery(request, access, conversation_id, thread_id)
    return proposal


@router.post(
    "/{conversation_id}/turns/stream",
    dependencies=[run_admission],
    response_class=StreamingResponse,
)
async def stream_turn(
    conversation_id: UUID, payload: CoachTurn, request: Request, access: Access
) -> StreamingResponse:
    factory = get_db_session_factory(request)
    thread_id = await CoachBindings(factory).require(
        access.context, **binding_keys(access, conversation_id)
    )
    evidence = payload.evidence()
    personal = None
    if payload.learning_context is not None:
        # Bind retry identity to authorized facts. A renewed time window and
        # signature must never create another charge or enter the model.
        evidence["learning_facts"] = verify_learning(
            payload.learning_context,
            subject_id=access.subject_id,
            conversation_id=conversation_id,
            client_token=payload.client_token,
            problem_id=payload.page_context.problem_id if payload.page_context else None,
        )
        personal = profile_task(payload.input_text, evidence["learning_facts"])
    check_private_input(payload.input_text, evidence)
    # Keep the pre-v1 digest byte-for-byte stable for sites without a renderer.
    identity = {"input_text": payload.input_text, "evidence": evidence}
    project = evidence.get("learning_facts", {}).get("project")
    if project is not None:
        # Bind every signed source to the retry. Project only the current
        # selection, without any history from previous grants.
        settings = getattr(request.app.state, "settings", None) if request is not None else None
        try:
            source = interview_evidence(
                parse_material(project["material"]),
                strategy=settings.coach_project_strategy
                if isinstance(settings, Settings)
                else "current",
            )
        except ValueError:
            raise AgentHubError("VALIDATION_ERROR", "Invalid project material.", 422) from None
        await reserve_request(
            factory,
            access.context,
            thread_id=thread_id,
            client_token=payload.client_token,
            digest=canonical_json_hash(identity),
        )
        return await submit_coach_turn(
            request=request,
            access=access,
            thread_id=thread_id,
            input_text=payload.input_text,
            client_token=payload.client_token,
            material_text=selection_data(source),
            model_task=selection_task(source),
            project_source=source,
        )
    if payload.presentation is not None:
        identity["presentation"] = payload.presentation
    if payload.view_event is not None:
        # Bind the original selection, not a reconstructed caption or service identifier
        # in the learning history. A changed source, frame or local input is a new request.
        event = payload.view_event.model_dump(mode="json", exclude_none=True)
        identity["view_event"] = event
        material = await selection_material(factory, access, thread_id, event)
    else:
        material = render_material(evidence)
    hidden = (
        project_hidden_name(payload.input_text)
        if payload.study_mode == "auto" and payload.learning_context is None
        else None
    )
    practice = plan_practice(payload) if hidden is None else None
    practice_step = practice.step if practice and not practice.needs_history else None
    lesson = lesson_task(payload)
    if practice_step is not None:
        # Keep attachments in the retry identity, never in an engineering
        # exercise. The confirmed text supplies the visible experiment state.
        material = ""
        lesson = practice.task(payload.input_text)
    exact = (
        exact_answer_task(payload)
        if not material and hidden is None and lesson is None and personal is None
        else None
    )
    plan = None
    if (
        exact is None
        and payload.presentation
        and hidden is None
        and practice_step is None
        and (
            payload.presentation != "code-v1"
            or contains_full_source(material, payload.practice_snapshot)
        )
    ):
        plan = plan_presentation(payload, lesson=lesson)
    task = (
        plan.model_task if plan else hidden or lesson or personal or exact or concise_reply(payload)
    )
    if (
        exact is None
        and not material
        and hidden is None
        and lesson is None
        and personal is None
        and (plan is None or (plan.view_problem_id is None and plan.requested_view is None))
    ):
        task = add_answer_evidence(payload, task, interactive=plan is not None)
    if payload.view_event is not None:
        task = feedback_task(task or payload.input_text)
    # A text-only veto must not disable stream redaction. It also must not
    # grant a renderer just because the provider returned a valid header.
    text_only = payload.presentation == "interactive-v1" and plan is None
    if text_only:
        task = (task or payload.input_text) + "\n本轮仅用正文作答，不输出任何组件或控制标记。"
    # The client cannot select a provider mode. Only an uncomplicated, standalone
    # question may opt in, after all presentation and consent decisions.
    immediate = (
        plan is None
        and not material
        and hidden is None
        and lesson is None
        and personal is None
        and not requires_deep_answer(payload)
        and prefer_immediate_text(payload)
    )
    if immediate and task is None:
        task = payload.input_text
    await reserve_request(
        factory,
        access.context,
        thread_id=thread_id,
        client_token=payload.client_token,
        digest=canonical_json_hash(identity),
    )
    return await submit_coach_turn(
        request=request,
        access=access,
        thread_id=thread_id,
        input_text=payload.input_text,
        client_token=payload.client_token,
        material_text=material,
        model_task=task,
        practice_step=practice_step,
        practice_followup=practice if practice_step is None else None,
        presentation_choices=plan.choices if plan else (),
        view_problem_id=plan.view_problem_id if plan else None,
        requested_view=plan.requested_view if plan else None,
        redact_interactive=text_only,
        prefer_immediate_text=immediate,
        prefer_balanced_text=(
            not immediate
            and text_only
            and not material
            and hidden is None
            and lesson is None
            and personal is None
            and prefer_balanced_text(payload)
        ),
        suggest_topic=bool(
            plan
            and payload.presentation == "interactive-v1"
            and not evidence
            and payload.view_event is None
            and plan.requested_view is None
        ),
    )
