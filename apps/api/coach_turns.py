"""Prepare and replay Coach turns exclusively through the dedicated inline runtime."""

import re
from collections.abc import AsyncGenerator
from contextlib import aclosing
from functools import partial
from uuid import UUID

from fastapi import Request

from apps.api.coach_auth import CoachAccess
from apps.api.coach_practice import Practice, continues_practice
from apps.api.coach_revocation import CoachStreamResponse, pin_delivery
from apps.api.coach_runtime import get_coach_runtime
from apps.api.coach_version import require_coach_version
from apps.api.run_stream_response import RunStreamResponse
from packages.agent_runtime import coach_scope
from packages.agent_runtime.events import AgentEvent
from packages.agent_runtime.models import AgentRun
from packages.agent_runtime.turn_material import TurnMaterial, bind_turn_material
from packages.core.errors.exceptions import AgentHubError
from packages.core.project_material import ProjectEvidence
from packages.evaluation.thread_adapter import ThreadProtection
from packages.model_gateway.contracts import has_visible_content
from packages.threads.coach_binding import CoachBindings
from packages.threads.service import PreparedTurnRun, ThreadService

# HTTP reads must include the reservation and live binding in the Run query.
require_coach_run = partial(coach_scope.require_coach_run, live_request=True)
EMPTY_RESPONSE = "AGENT_MODEL_EMPTY_RESPONSE"
_TERMINAL = {
    "SUCCEEDED": "run.completed",
    "CANCELLED": "run.cancelled",
    "FAILED": "run.failed",
    "NEEDS_ATTENTION": "run.failed",
}


def empty_completion(status: str, output: str | None) -> bool:
    """Only a terminal Run can confirm an empty answer, never a missing frame."""
    return status == "SUCCEEDED" and not has_visible_content(output or "")


def _empty_failure(event: AgentEvent) -> AgentEvent:
    # Project a historical receipt without changing its cursor or stored audit record.
    return AgentEvent(
        sequence=event.sequence,
        type="run.failed",
        event_id=event.event_id,
        request_id=event.request_id,
        run_id=event.run_id,
        agent_version_id=event.agent_version_id,
        step_id=event.step_id,
        timestamp=event.timestamp,
        payload={
            **{
                k: event.payload[k]
                for k in ("model_step_count", "tool_call_count")
                if k in event.payload
            },
            "status": "FAILED",
            "failure_code": EMPTY_RESPONSE,
        },
    )


async def coach_events(
    stream: AsyncGenerator[AgentEvent, None], run: AgentRun, cursor: int = 0
) -> AsyncGenerator[AgentEvent, None]:
    """Stop on inconsistent frames. The caller can still query the original Run."""
    async with aclosing(stream):
        async for event in stream:
            if (
                event.run_id != str(run.id)
                or event.agent_version_id != str(run.agent_version_id)
                or type(event.sequence) is not int
                or event.sequence <= cursor
            ):
                return
            cursor = event.sequence
            terminal = _TERMINAL.get(run.status)
            if terminal and event.type in _TERMINAL.values() and event.type != terminal:
                return
            if terminal and event.type == "message.delta" and hasattr(run, "final_output"):
                # A terminal replay has only durable events, never a stale hub's draft text.
                continue
            if event.type == "run.completed":
                if empty_completion(run.status, run.final_output):
                    yield _empty_failure(event)
                    return
                output = event.payload.get("output")
                # Live producers can still have a RUNNING snapshot. A broken
                # frame alone cannot authorize settlement. Reconcile via GET.
                if not has_visible_content(output or "") or (
                    run.status == "SUCCEEDED" and run.final_output != output
                ):
                    return
            yield event
            # Neither a live producer nor replay may append text after the
            # durable outcome. A cancellation request alone is not terminal.
            if event.type in _TERMINAL.values():
                return


def _missing() -> AgentHubError:
    return AgentHubError("THREAD_NOT_FOUND", "The thread was not found.", 404)


def coach_threads(factory, *, runtime=None) -> ThreadService:
    return ThreadService(
        factory, run_service=runtime, thread_protection=ThreadProtection(), coach_only=True
    )


_FORMAT_REQUEST = re.compile(
    r"只需|只用|仅|只[给答回写说输要]|一句|[一1]行|简短|简答|不要|不加|限定|标题|格式|"
    r"\d+\s*[字句行]|原样|逐字|翻译|代码|[\r\n`@]|https?://|\d{6}|"
    r"\b(?:json|xml|yaml|csv|only|verbatim|translate|briefly)\b",
    re.I,
)


def _first_topic(task: str, question: str) -> str:
    """A normal heading doubles as the session name. Never add another model call."""
    if _FORMAT_REQUEST.search(question):
        return task
    return task + (
        "\n保留原首行视图规则。若适合展开讲解，正文开头用一个 Markdown 二级标题"
        "（## 后加空格和 4 至 16 字主题）概括具体知识点，便于在对话列表找到。"
        "不要写人名、账号、私密数据、网址或示例数值。寒暄、澄清、短答、限定格式"
        "或不宜公开概括的问题直接回答，省略标题。"
    )


async def submit_coach_turn(
    request: Request,
    access: CoachAccess,
    thread_id: UUID,
    input_text: str,
    client_token: str,
    material_text: str = "",
    model_task: str | None = None,
    presentation_choices: tuple[str, ...] = (),
    view_problem_id: int | None = None,
    redact_interactive: bool = False,
    requested_view: str | None = None,
    suggest_topic: bool = False,
    prefer_immediate_text: bool = False,
    prefer_balanced_text: bool = False,
    practice_step: str | None = None,
    practice_followup: Practice | None = None,
    project_source: ProjectEvidence | None = None,
) -> RunStreamResponse:
    context = access.context
    if context.execution_origin != "API":
        raise _missing()
    try:
        conversation_id = UUID(str(request.path_params["conversation_id"]))
        actor_id = UUID(context.user_id or "")
    except (KeyError, ValueError):
        raise _missing() from None

    runtime = get_coach_runtime(request)
    factory = runtime.session_factory
    bindings = CoachBindings(factory)

    async def check_binding() -> None:
        bound = await bindings.require(
            context,
            subject_id=access.subject_id,
            agent_id=access.agent_id,
            conversation_id=conversation_id,
        )
        if bound != thread_id:
            raise _missing()

    await check_binding()
    service = coach_threads(factory, runtime=runtime)
    thread, version_id = await service.resolve_agent_version(context, thread_id)
    if (
        thread.id != thread_id
        or thread.agent_id != access.agent_id
        or thread.created_by != actor_id
    ):
        raise _missing()
    await require_coach_version(factory, access, version_id)
    turn, new_run = await service.open_submission(
        context,
        thread_id,
        user_input=input_text,
        client_token=client_token,
        agent_version_id=version_id,
    )
    # A retried token can predate the current active version.
    if (
        turn.thread_id != thread_id
        or turn.client_token != client_token
        or turn.agent_version_id is None
        or turn.user_input != input_text.strip()
    ):
        raise _missing()
    historical = turn.agent_version_id != version_id
    if historical:
        # Never let a migrated conversation dispatch a new call under an old pin.
        if turn.agent_run_id is None:
            raise _missing()
        await require_coach_version(factory, access, turn.agent_version_id, attached_replay=True)
    if new_run is not None:
        prepared = PreparedTurnRun(turn, new_run.id, new_run, reused=False)
    else:
        prepared = await service.ensure_stream_run(
            context, thread_id=thread_id, agent_version_id=turn.agent_version_id, turn=turn
        )
    # ThreadService permits a generic retry to claim an apparently unstarted
    # Run. A Coach reconnect is a reader even before the first producer claims
    # its lease. It cannot supply material or close the original producer.
    producer = prepared.run is not None and not getattr(prepared, "reused", False)

    async def checked_run() -> AgentRun:
        current = await require_coach_run(
            factory, context, thread_id=thread_id, agent_id=access.agent_id, run_id=prepared.run_id
        )
        if (
            current.thread_id != thread_id
            or current.thread_turn_id != turn.id
            or current.agent_version_id != turn.agent_version_id
            or current.id != prepared.run_id
            or turn.agent_run_id != current.id
            or (
                prepared.run is not None
                and (
                    prepared.run.id != current.id
                    or prepared.run.agent_version_id != current.agent_version_id
                )
            )
        ):
            raise _missing()
        return current

    try:
        run = await checked_run()
    except AgentHubError as error:
        # DELETE may have scanned just before attach_run committed. Never
        # close a failed ownership check without separate proof of revocation.
        if (
            error.code == "AGENT_RUN_NOT_FOUND"
            and producer
            and prepared.run_id == turn.agent_run_id
            and prepared.run_id
            in await coach_scope.active_coach_runs(
                factory, context, thread_id=thread_id, agent_id=access.agent_id
            )
        ):
            await runtime.close_unstarted_stream(context, run_id=prepared.run_id)
        raise
    try:
        if historical and not producer:
            await require_coach_version(factory, access, run.agent_version_id, attached_replay=True)
        else:
            await require_coach_version(factory, access, run.agent_version_id)
        if (
            producer
            and practice_followup
            and await continues_practice(
                factory, access, thread_id, turn.sequence, practice_followup
            )
        ):
            # Only the new producer may switch a contextual answer to text.
            # Do not inherit a widget, reference notes or effort from the fallback.
            practice_step = practice_followup.step
            model_task = practice_followup.task(input_text)
            material_text = ""
            redact_interactive = redact_interactive or presentation_choices == ("interactive_v1",)
            presentation_choices = ()
            view_problem_id = requested_view = None
            suggest_topic = prefer_immediate_text = prefer_balanced_text = False
        await check_binding()
    except AgentHubError:
        if producer:
            await runtime.close_unstarted_stream(context, run_id=run.id)
        raise

    pin_delivery(
        request,
        access,
        conversation_id,
        thread_id,
        run_id=run.id,
        turn_id=turn.id,
        version_id=run.agent_version_id,
    )
    on_unstarted = None
    if not producer:
        stream = runtime.attach_stream(context, run_id=run.id)
    else:
        if suggest_topic and model_task and turn.sequence == 1:
            model_task = _first_topic(model_task, turn.user_input)

        async def with_material():
            # Only the producer inherits the material. Attach/replay reads persisted events.
            material = TurnMaterial(
                run.id,
                material_text,
                model_task,
                presentation_choices=presentation_choices,
                view_problem_id=view_problem_id,
                redact_interactive=redact_interactive,
                requested_view=requested_view,
                prefer_immediate_text=prefer_immediate_text,
                prefer_balanced_text=prefer_balanced_text,
                practice_step=practice_step,
                project_source=project_source,
            )
            with bind_turn_material(material):
                hub = await runtime.open_stream(
                    context,
                    agent_version_id=run.agent_version_id,
                    input_text=turn.user_input,
                    prepared_run=run,
                )
            async with aclosing(hub.subscribe()) as subscription:
                async for event in subscription:
                    yield event

        stream = (
            with_material()
            if material_text or model_task is not None
            else runtime.stream(
                context,
                agent_version_id=run.agent_version_id,
                input_text=turn.user_input,
                prepared_run=run,
                graceful_disconnect=True,
            )
        )

        # Two same-key POSTs can both prepare before the producer claims its
        # lease. A failed header send must not close the other response's Run.
        state = request.app.state
        if not hasattr(state, "coach_preparations"):
            state.coach_preparations = {}
        pending = state.coach_preparations
        pending[run.id] = pending.get(run.id, 0) + 1

        def release() -> bool:
            pending[run.id] -= 1
            if pending[run.id]:
                return False
            del pending[run.id]
            return True

        async def on_unstarted() -> None:
            if release():
                await runtime.close_unstarted_stream(context, run_id=run.id)

    async def check_start() -> None:
        nonlocal stream, run
        await check_binding()
        current = await checked_run()
        run = current
        # The winner can finish, acquire the lease, or register a live hub
        # between preparation and ASGI's first read. Follow its durable prefix.
        if producer and (
            current.status != "RUNNING"
            or current.execution_owner is not None
            or runtime.stream_registry.get(run.id) is not None
        ):
            stream = runtime.attach_stream(context, run_id=run.id, prepared_run=current)

    async def events():
        try:
            async with aclosing(coach_events(stream, run)) as source:
                async for event in source:
                    yield event
        finally:
            if producer:
                release()

    return CoachStreamResponse(
        request,
        thread_id,
        events(),
        check_start,
        recheck=check_binding,
        on_unstarted=on_unstarted,
        # Only the scoped Run can identify the version of a replayed turn.
        headers={
            "X-AgentHub-Run-Id": str(run.id),
            "X-AgentHub-Turn-Id": str(run.thread_turn_id),
            "X-AgentHub-Thread-Id": str(run.thread_id),
            "X-AgentHub-Agent-Version-Id": str(run.agent_version_id),
        },
    )
