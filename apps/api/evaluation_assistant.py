"""Resolve an evaluation goal without executing, publishing or reading any case content."""

from __future__ import annotations

import re
import unicodedata
from decimal import Decimal
from uuid import UUID

from fastapi import APIRouter, Depends, Request, Response
from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictStr, model_validator

from apps.api.dependencies import get_db_session_factory
from apps.api.knowledge_dependencies import (
    get_agent_run_workspace_context,
    get_citation_qa_generator,
)
from packages.agent_runtime.context_budget import (
    ApproxTokenEstimator,
    ContextBudgetConfig,
    ContextBudgetPolicy,
    ContextCategory,
)
from packages.control_plane.rbac import EVALUATION_MANAGE
from packages.core.errors.exceptions import AgentHubError
from packages.core.execution_context.models import WorkspaceExecutionContext
from packages.core.redaction import redact_value
from packages.evaluation.intent import (
    MODEL_INSTRUCTION,
    OBJECTIVES,
    Suggestion,
    model_suggestion,
    offline_suggestion,
)
from packages.evaluation.scoring.catalog import RECIPES
from packages.evaluation.scoring.intent_matches import match_development
from packages.memory.admission import sensitive_memory_text
from packages.model_gateway.contracts import (
    PROVIDER_EGRESS_POLICY_VERSION,
    AliyunDeepSeekRequestMode,
    ModelMessage,
    ModelRequest,
    ProviderEgress,
    ResolvedModelExecutionPlan,
    ResolvedModelExecutionProfile,
)
from packages.model_gateway.errors import ModelGatewayError
from packages.model_gateway.profile_resolution import ModelProfileResolver
from packages.model_gateway.repositories import SqlAlchemyModelGatewayRepository

router = APIRouter()
_context = Depends(get_agent_run_workspace_context)


class PlanIntent(BaseModel):
    """Exactly one route: describe a goal, or select an explicit catalog option."""

    model_config = ConfigDict(extra="forbid")
    goal: StrictStr | None = Field(default=None, min_length=1, max_length=400, repr=False)
    choice: StrictStr | None = Field(default=None, min_length=1, max_length=48)
    model_profile_id: UUID | None = None
    model_consent: StrictBool = False

    @model_validator(mode="after")
    def validate_source(self):
        if (self.goal is None) == (self.choice is None):
            raise ValueError("Select a task or describe your goal.")
        if self.choice is not None and self.choice not in OBJECTIVES:
            raise ValueError("Unknown evaluation task.")
        if self.model_consent != (self.model_profile_id is not None) or (
            self.model_consent and self.goal is None
        ):
            raise ValueError("Model use requires a goal, profile and consent.")
        if self.goal is not None:
            text = unicodedata.normalize("NFKC", self.goal).strip()
            if (
                not text
                or len(text) > 400
                or any(unicodedata.category(c) in {"Cc", "Cf", "Cs"} for c in text)
                or redact_value(text) != text
                or sensitive_memory_text(text)
                or re.search(r"[\w.+-]+@[\w.-]+\.\w+|https?://|(?<!\d)\d{11,}(?!\d)", text, re.I)
            ):
                raise ValueError("Enter a short goal without credentials or personal details.")
        return self


async def _resolve(session, context, profile_id: UUID):
    # Read the enabled route metadata without decrypting provider credentials.
    repo = SqlAlchemyModelGatewayRepository(session)
    try:
        profile = (await ModelProfileResolver(repo).resolve_chain(context, profile_id))[0]
    except ModelGatewayError:
        # Disabled, unknown and foreign profiles have the same outward behavior.
        raise AgentHubError(
            "EVALUATION_PLANNER_MODEL_UNAVAILABLE", "Choose an available model.", 422
        ) from None
    route = await repo.get_enabled_route(context, profile.provider_credential_id)
    if (
        route is None
        or profile.id != profile_id
        or profile.workspace_id != UUID(context.workspace_id)
    ):
        raise AgentHubError(
            "EVALUATION_PLANNER_MODEL_UNAVAILABLE", "Choose an available model.", 422
        )
    # Only the selected destination. The plan and the request both default to one attempt.
    return ResolvedModelExecutionPlan(
        primary=ResolvedModelExecutionProfile(
            id=profile.id,
            workspace_id=profile.workspace_id,
            provider_credential_id=profile.provider_credential_id,
            model=profile.model,
            provider=route.provider,
            temperature=Decimal(0),
            max_tokens=min(64, profile.max_tokens),
            timeout_seconds=min(Decimal(12), profile.timeout_seconds),
            capabilities=profile.capabilities,
            provider_egress=ProviderEgress(PROVIDER_EGRESS_POLICY_VERSION, route.base_url),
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
    if plan.primary.capabilities.aliyun_deepseek_non_thinking:
        mode = AliyunDeepSeekRequestMode.NON_THINKING
    return ModelRequest(messages=budget.messages, request_mode=mode, prefer_immediate_text=True)


async def _recheck(request: Request) -> None:
    # Installed by get_agent_run_workspace_context. Fail closed on a missing guard.
    check = getattr(request.state, "check_run_delivery", None)
    try:
        if check is not None and await check():
            return
    except AgentHubError as exc:
        if exc.status_code not in (401, 403, 404):
            raise
    # A 401 here might cause the browser to replay a paid classification.
    # Initial authentication still reports 401 before entering this endpoint.
    raise AgentHubError("FORBIDDEN", "Evaluation access changed.", 403)


async def _classify(request, context, body):
    factory = get_db_session_factory(request)
    try:
        async with factory() as session:
            plan = await _resolve(session, context, body.model_profile_id)
        model_request = _classify_request(plan, body.goal)
        generator = await get_citation_qa_generator(request)

        async def before_dispatch():
            await _recheck(request)
            async with factory() as session:
                if await _resolve(session, context, body.model_profile_id) != plan:
                    raise AgentHubError(
                        "EVALUATION_PLANNER_MODEL_CHANGED", "Review the selected model again.", 409
                    )

        answer = await generator.generate_resolved(
            context, plan, model_request, before_provider_attempt=before_dispatch
        )
    except AgentHubError as exc:
        if exc.status_code == 401:
            # The global web client retries a 401 once. Never replay a possibly dispatched call.
            raise AgentHubError("FORBIDDEN", "Evaluation access changed.", 403) from None
        raise
    except ModelGatewayError:
        raise AgentHubError(
            "EVALUATION_PLANNER_MODEL_UNAVAILABLE",
            "The model did not produce a trusted plan. You can use local routing.",
            502,
        ) from None
    await _recheck(request)
    choice = Suggestion()
    if not answer.tool_calls and answer.finish_reason in (None, "stop", "end_turn", "STOP"):
        choice = model_suggestion(answer.content)
    usage = answer.usage
    cost = answer.cost_estimate
    return choice, {
        "input_tokens": usage.input_tokens if usage else None,
        "output_tokens": usage.output_tokens if usage else None,
        "amount": str(cost.amount) if cost and cost.amount.is_finite() else None,
        "currency": cost.currency if cost and cost.amount.is_finite() else None,
    }


@router.post("/intent-plan")
async def plan_intent(
    workspace_id: UUID,
    body: PlanIntent,
    request: Request,
    response: Response,
    context: WorkspaceExecutionContext = _context,
) -> dict:
    """Plan only. Explicit profile creation and all formal experiments remain separate."""
    if (
        not context.user_id
        or str(workspace_id) != context.workspace_id
        or not {EVALUATION_MANAGE, "workspace_read", "agent_run"}.issubset(context.permissions)
    ):
        raise AgentHubError("FORBIDDEN", "Cannot plan evaluations in this workspace.", 403)
    response.headers["Cache-Control"] = "private, no-store"
    usage = None
    if body.choice is not None:
        suggestion = Suggestion(body.choice)
        source = "choice"
    elif body.model_consent:
        suggestion, usage = await _classify(request, context, body)
        source = "model"
    else:
        suggestion = offline_suggestion(body.goal or "")
        source = "local"
    task = suggestion.task
    recipe = next((r for r in RECIPES if r.key == task), None)
    matches = None
    if recipe and recipe.category:
        async with get_db_session_factory(request)() as session:
            matches = await match_development(session, workspace_id, task)
    await _recheck(request)
    return {
        "task": task,
        "source": source,
        "options": list(suggestion.options),
        "recipe": recipe.describe() if recipe else None,
        "matches": matches,
        "meter": usage,
    }
