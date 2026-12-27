"""Plan evaluations from a goal or catalog choice. No runs, publication or case content."""

from __future__ import annotations

import inspect
from collections.abc import Awaitable, Callable
from decimal import Decimal
from typing import Any, Protocol, TypeGuard
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from packages.agent_runtime.context_budget import (
    ApproxTokenEstimator,
    ContextBudgetConfig,
    ContextBudgetPolicy,
    ContextCategory,
)
from packages.core.errors.exceptions import AgentHubError
from packages.core.execution_context.models import WorkspaceExecutionContext
from packages.core.http.quota import QuotaError
from packages.evaluation.intent import (
    MODEL_INSTRUCTION,
    Suggestion,
    model_suggestion,
    offline_suggestion,
)
from packages.evaluation.scoring.catalog import RECIPES
from packages.evaluation.scoring.intent_matches import match_development
from packages.model_gateway.contracts import (
    PROVIDER_EGRESS_POLICY_VERSION,
    AliyunDeepSeekRequestMode,
    ModelMessage,
    ModelRequest,
    ModelResponse,
    ProviderEgress,
    ResolvedModelExecutionPlan,
    ResolvedModelExecutionProfile,
    ResolvedModelGenerator,
    has_visible_content,
)
from packages.model_gateway.errors import (
    EmptyModelResponseError,
    ModelGatewayError,
    ModelGatewayErrorCode,
)
from packages.model_gateway.profile_resolution import ModelProfileResolver
from packages.model_gateway.public_errors import public_model_error, unknown_model_outcome
from packages.model_gateway.repositories import SqlAlchemyModelGatewayRepository
from packages.model_gateway.run_budget_adapter import ModelAttemptBudgetError

_Recheck = Callable[[], Awaitable[None]]
_GeneratorFactory = Callable[[], Awaitable[ResolvedModelGenerator]]


class _GuardedGenerator(Protocol):
    """Planning needs an authorization check at dispatch, after gateway preparation."""

    async def generate_resolved(
        self,
        context: WorkspaceExecutionContext,
        plan: ResolvedModelExecutionPlan,
        request: ModelRequest,
        *,
        before_provider_attempt: _Recheck,
    ) -> ModelResponse: ...


def _supports_guard(generator: ResolvedModelGenerator) -> TypeGuard[_GuardedGenerator]:
    try:
        parameters = inspect.signature(generator.generate_resolved).parameters
    except (TypeError, ValueError):
        return False
    hook = parameters.get("before_provider_attempt")
    return hook is not None and hook.kind in (
        inspect.Parameter.KEYWORD_ONLY,
        inspect.Parameter.POSITIONAL_OR_KEYWORD,
    )


class _DispatchRefusal(ModelAttemptBudgetError):
    """Keep a planner refusal distinct from a normalized provider failure."""

    def __init__(self, refusal: AgentHubError):
        super().__init__(refusal.code, "Planner dispatch refused.")
        self.refusal = refusal


async def _resolve(
    session: AsyncSession, context: WorkspaceExecutionContext, profile_id: UUID
) -> ResolvedModelExecutionPlan:
    # Read the enabled route metadata without decrypting provider credentials.
    repo = SqlAlchemyModelGatewayRepository(session)
    unavailable = AgentHubError(
        "EVALUATION_PLANNER_MODEL_UNAVAILABLE", "Choose an available model.", 422
    )
    try:
        profile = (await ModelProfileResolver(repo).resolve_chain(context, profile_id))[0]
    except ModelGatewayError:
        # Disabled, unknown and foreign profiles have the same outward behavior.
        raise unavailable from None
    route = await repo.get_enabled_route(context, profile.provider_credential_id)
    if (
        route is None
        or profile.id != profile_id
        or profile.workspace_id != UUID(context.workspace_id)
    ):
        raise unavailable
    try:
        egress = ProviderEgress(PROVIDER_EGRESS_POLICY_VERSION, route.base_url)
    except ValueError:
        raise unavailable from None
    # Only the selected destination. The plan and the request both default to one attempt.
    return ResolvedModelExecutionPlan(
        primary=ResolvedModelExecutionProfile(
            id=profile.id,
            workspace_id=profile.workspace_id,
            provider_credential_id=profile.provider_credential_id,
            model=profile.model,
            provider=route.provider,
            temperature=profile.temperature,
            max_tokens=min(64, profile.max_tokens),
            timeout_seconds=min(Decimal(12), profile.timeout_seconds),
            capabilities=profile.capabilities,
            provider_egress=egress,
        )
    )


def _classify_request(plan: ResolvedModelExecutionPlan, goal: str) -> ModelRequest:
    messages = (ModelMessage("system", MODEL_INSTRUCTION), ModelMessage("user", goal))
    budget = ContextBudgetPolicy(
        plan,
        ContextBudgetConfig(reserved_output_tokens=plan.primary.max_tokens),
        estimator=ApproxTokenEstimator(),
    ).admit(messages, (ContextCategory.SYSTEM_PROMPT, ContextCategory.CURRENT_USER_TASK))
    if budget.usage.truncated or budget.messages != messages:
        raise AgentHubError(
            "EVALUATION_PLANNER_INPUT_TOO_LONG", "The goal must fit in the model context.", 422
        )
    mode = AliyunDeepSeekRequestMode.PROVIDER_DEFAULT
    caps = plan.primary.capabilities
    if caps.aliyun_deepseek_non_thinking and caps.reasoning_mode is None:
        # The selector mode is route-aware. Explicit profile reasoning policy wins.
        mode = AliyunDeepSeekRequestMode.SELECTOR_NON_THINKING
    return ModelRequest(messages=budget.messages, request_mode=mode, prefer_immediate_text=True)


def _meter(answer: ModelResponse) -> dict[str, Any]:
    usage = answer.usage
    cost = answer.cost_estimate
    if cost is not None and not cost.amount.is_finite():
        cost = None
    return {
        "input_tokens": usage.input_tokens if usage else None,
        "output_tokens": usage.output_tokens if usage else None,
        "amount": str(cost.amount) if cost else None,
        "currency": cost.currency if cost else None,
    }


async def _classify(
    context: WorkspaceExecutionContext,
    goal: str,
    profile_id: UUID,
    session_factory: async_sessionmaker[AsyncSession],
    generator_factory: _GeneratorFactory,
    recheck: _Recheck,
) -> tuple[Suggestion, dict[str, Any], bool]:
    async with session_factory() as session:
        plan = await _resolve(session, context, profile_id)
    model_request = _classify_request(plan, goal)
    generator = await generator_factory()
    if not _supports_guard(generator):
        raise AgentHubError(
            "EVALUATION_PLANNER_MODEL_UNAVAILABLE", "Guarded model planning is unavailable.", 503
        )

    admitted = False

    async def before_dispatch() -> None:
        nonlocal admitted
        if admitted:
            raise ModelAttemptBudgetError("UNKNOWN_OUTCOME", "Duplicate planner attempt.")
        try:
            await recheck()
            async with session_factory() as session:
                current = await _resolve(session, context, profile_id)
        except AgentHubError as exc:
            if exc.code != "EVALUATION_PLANNER_MODEL_UNAVAILABLE":
                raise _DispatchRefusal(exc) from None
            current = None
        if current != plan:
            raise _DispatchRefusal(
                AgentHubError(
                    "EVALUATION_PLANNER_MODEL_CHANGED", "Review the selected model again.", 409
                )
            )
        admitted = True

    empty = False
    try:
        answer = await generator.generate_resolved(
            context, plan, model_request, before_provider_attempt=before_dispatch
        )
    except _DispatchRefusal as exc:
        raise exc.refusal from None
    except ModelAttemptBudgetError as exc:
        raise public_model_error(exc) from None
    except EmptyModelResponseError as exc:
        if exc.response is None:
            raise public_model_error(exc) from None
        empty = True
        answer = exc.response
    except ModelGatewayError as exc:
        # A direct quota refusal can be normalized by a custom gateway before
        # the hook. Never infer a refusal from a failure after admission.
        if (
            not admitted
            and exc.code == ModelGatewayErrorCode.MODEL_BAD_RESPONSE
            and isinstance(exc.__context__, QuotaError)
        ):
            raise public_model_error(exc.__context__) from None
        raise public_model_error(
            exc, invalid_response_code="EVALUATION_PLANNER_MODEL_UNAVAILABLE"
        ) from None
    if not admitted:
        # A broken generator may already have sent the request. Do not accept its output.
        raise unknown_model_outcome()
    await recheck()
    choice = Suggestion()
    empty = empty or (not answer.tool_calls and not has_visible_content(answer.content))
    if (
        not empty
        and not answer.tool_calls
        and answer.finish_reason in (None, "stop", "end_turn", "STOP")
    ):
        choice = model_suggestion(answer.content)
    return choice, _meter(answer), empty


async def plan_evaluation(
    *,
    context: WorkspaceExecutionContext,
    goal: str | None,
    choice: str | None,
    model_profile_id: UUID | None,
    session_factory: async_sessionmaker[AsyncSession],
    generator_factory: _GeneratorFactory,
    recheck: _Recheck,
) -> dict[str, Any]:
    """Resolve a validated request. Only the consented model path builds a generator."""
    meter = None
    empty = False
    if choice is not None:
        suggestion = Suggestion(choice)
        source = "choice"
    elif model_profile_id is not None and goal is not None:
        suggestion, meter, empty = await _classify(
            context, goal, model_profile_id, session_factory, generator_factory, recheck
        )
        source = "model"
    else:
        suggestion = offline_suggestion(goal or "")
        source = "local"
    task = suggestion.task
    recipe = next((r for r in RECIPES if r.key == task), None)
    matches = None
    if recipe and recipe.category:
        async with session_factory() as session:
            matches = await match_development(session, UUID(context.workspace_id), task)
    await recheck()
    return {
        "task": task,
        "source": source,
        "status": "EMPTY_RESPONSE" if empty else "CLARIFY" if task == "CLARIFY" else "OK",
        "options": list(suggestion.options),
        "recipe": recipe.describe() if recipe else None,
        "matches": matches,
        "meter": meter,
    }
