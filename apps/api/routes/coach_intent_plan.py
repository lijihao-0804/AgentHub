"""One authenticated, stateless model recommendation. Never executes site actions."""

import inspect
import json
import os
from dataclasses import replace
from decimal import Decimal
from uuid import UUID

from fastapi import APIRouter, Request, Response

from apps.api.coach_auth import coach_access
from apps.api.coach_plan import INSTRUCTION, Plan, _unique, clarify, proposal, validate_goal
from apps.api.coach_version import require_coach_version
from apps.api.dependencies import get_db_session_factory
from apps.api.knowledge_dependencies import get_citation_qa_generator
from apps.api.routes.coach import Access
from apps.api.run_stream_response import run_admission
from packages.agent_runtime.intent_request import intent_request
from packages.core.errors.exceptions import AgentHubError
from packages.core.http.quota import QuotaError
from packages.model_gateway.contracts import ModelResponse, ModelUsage, ResolvedModelExecutionPlan
from packages.model_gateway.errors import EmptyModelResponseError, ModelGatewayError
from packages.model_gateway.public_errors import public_model_error, unknown_model_outcome
from packages.model_gateway.run_budget_adapter import ModelAttemptBudgetError

router = APIRouter(prefix="/api/v1/coach/intent", tags=["coach"])


def _invalid() -> AgentHubError:
    return AgentHubError("VALIDATION_ERROR", "Invalid planning request.", 422)


async def _read(request: Request) -> str:
    types = request.headers.getlist("content-type")
    if (
        request.scope.get("query_string")
        or "content-encoding" in request.headers
        or len(types) != 1
        or types[0].split(";", 1)[0].strip().lower() != "application/json"
    ):
        raise _invalid()
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > 4096:
            raise _invalid()
        body.extend(chunk)
    try:
        obj = json.loads(body.decode("utf8"), object_pairs_hook=_unique)
    except (ValueError, RecursionError):
        raise _invalid() from None
    if (
        not isinstance(obj, dict)
        or set(obj) != {"text", "model_consent"}
        or obj["model_consent"] is not True
        or not isinstance(obj["text"], str)
    ):
        raise _invalid()
    validate_goal(obj["text"])
    return obj["text"]


@router.post("/plan", dependencies=[run_admission])
async def choose_intent(request: Request, response: Response, access: Access) -> Plan:
    response.headers["Cache-Control"] = "private, no-store"
    text = await _read(request)
    try:
        version = UUID(os.environ["AGENTHUB_COACH_VERSION_ID"])
    except (KeyError, ValueError):
        raise AgentHubError("COACH_NOT_CONFIGURED", "Coach is unavailable.", 503) from None
    factory = get_db_session_factory(request)
    frozen = await require_coach_version(factory, access, version)
    route = frozen.model_plan.primary
    plan = ResolvedModelExecutionPlan(
        primary=replace(
            route,
            max_tokens=min(128, route.max_tokens),
            timeout_seconds=min(Decimal(12), route.timeout_seconds),
        )
    )
    model_input = intent_request(plan, INSTRUCTION, text)
    claimed = admitted = False

    async def recheck() -> None:
        fresh = await coach_access(request)
        if (
            fresh.agent_id,
            fresh.subject_id,
            fresh.context.workspace_id,
            fresh.context.user_id,
        ) != (
            access.agent_id,
            access.subject_id,
            access.context.workspace_id,
            access.context.user_id,
        ):
            raise AgentHubError("FORBIDDEN", "Planning access changed.", 403)
        if (await require_coach_version(factory, fresh, version)).model_plan != frozen.model_plan:
            raise AgentHubError("FORBIDDEN", "Planning access changed.", 403)

    async def guard() -> None:
        nonlocal claimed, admitted
        if claimed:
            raise ModelAttemptBudgetError("UNKNOWN_OUTCOME", "Duplicate planning attempt.")
        claimed = True
        await recheck()
        admitted = True

    try:
        generator = await get_citation_qa_generator(request)
        generate = generator.generate_resolved
        if "before_provider_attempt" not in inspect.signature(generate).parameters:
            raise AgentHubError("COACH_NOT_CONFIGURED", "Guarded planning unavailable.", 503)
        answer = await generate(access.context, plan, model_input, before_provider_attempt=guard)
    except EmptyModelResponseError as exc:
        if not exc.response:
            raise public_model_error(exc) from None
        answer = exc.response
    except (ModelAttemptBudgetError, QuotaError, ModelGatewayError) as exc:
        raise public_model_error(exc) from None
    except AgentHubError:
        raise
    except Exception:
        if admitted:
            raise unknown_model_outcome() from None
        raise AgentHubError("COACH_UNAVAILABLE", "Planning unavailable.", 503) from None
    if not admitted or not isinstance(answer, ModelResponse):
        raise unknown_model_outcome()
    await recheck()
    usage = answer.usage
    if isinstance(usage, ModelUsage) and all(
        type(n) is int and 0 <= n < 10**9 for n in (usage.input_tokens, usage.output_tokens)
    ):
        response.headers["X-Intent-Input-Tokens"] = str(usage.input_tokens)
        response.headers["X-Intent-Output-Tokens"] = str(usage.output_tokens)
    if answer.tool_calls or answer.finish_reason not in (None, "stop", "end_turn", "STOP"):
        return clarify()
    return proposal(answer.content, text)
