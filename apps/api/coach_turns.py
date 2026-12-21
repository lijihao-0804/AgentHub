"""Prepare and replay Coach turns exclusively through the dedicated inline runtime."""

from contextlib import aclosing
from uuid import UUID

from fastapi import Request

from apps.api.coach_auth import CoachAccess
from apps.api.coach_revocation import CoachStreamResponse
from apps.api.coach_runtime import get_coach_runtime
from apps.api.coach_version import require_coach_version
from apps.api.run_stream_response import RunStreamResponse
from packages.agent_runtime.coach_scope import require_coach_run
from packages.agent_runtime.turn_material import TurnMaterial, bind_turn_material
from packages.core.errors.exceptions import AgentHubError
from packages.evaluation.thread_adapter import ThreadProtection
from packages.threads.coach_binding import CoachBindings
from packages.threads.service import ThreadService


def _missing() -> AgentHubError:
    return AgentHubError("THREAD_NOT_FOUND", "The thread was not found.", 404)


def coach_threads(factory, *, runtime=None) -> ThreadService:
    return ThreadService(factory, run_service=runtime, thread_protection=ThreadProtection())


async def submit_coach_turn(
    request: Request,
    access: CoachAccess,
    thread_id: UUID,
    input_text: str,
    client_token: str,
    material_text: str = "",
    model_task: str | None = None,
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
    if thread.agent_id != access.agent_id or thread.created_by != actor_id:
        raise _missing()
    await require_coach_version(factory, access, version_id)
    turn = await service.open_turn(
        context,
        thread_id,
        user_input=input_text,
        client_token=client_token,
        agent_version_id=version_id,
    )
    # A retried token can predate the current active version.
    if turn.agent_version_id is None:
        raise _missing()
    if turn.agent_version_id != version_id:
        await require_coach_version(factory, access, turn.agent_version_id)
    prepared = await service.ensure_stream_run(
        context, thread_id=thread_id, agent_version_id=turn.agent_version_id, turn=turn
    )
    run = await require_coach_run(
        factory, context, thread_id=thread_id, agent_id=access.agent_id, run_id=prepared.run_id
    )
    if (
        run.thread_turn_id != turn.id
        or run.agent_version_id != turn.agent_version_id
        or run.id != prepared.run_id
        or turn.agent_run_id != run.id
        or (
            prepared.run is not None
            and (prepared.run.id != run.id or prepared.run.agent_version_id != run.agent_version_id)
        )
    ):
        raise _missing()
    try:
        await require_coach_version(factory, access, run.agent_version_id)
        await check_binding()
    except AgentHubError:
        if prepared.run is not None:
            await runtime.close_unstarted_stream(context, run_id=run.id)
        raise

    on_unstarted = None
    if prepared.run is None:
        stream = runtime.attach_stream(context, run_id=run.id)
    else:
        async def with_material():
            # Only the producer inherits the material. Attach/replay reads persisted events.
            with bind_turn_material(TurnMaterial(run.id, material_text, model_task)):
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

        async def on_unstarted() -> None:
            await runtime.close_unstarted_stream(context, run_id=run.id)

    return CoachStreamResponse(
        request,
        thread_id,
        stream,
        check_binding,
        on_unstarted=on_unstarted,
        headers={"X-AgentHub-Run-Id": str(run.id), "X-AgentHub-Turn-Id": str(turn.id)},
    )
