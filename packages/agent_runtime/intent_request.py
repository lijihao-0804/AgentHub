"""Bounded model classification without history, tool access or automatic retries."""

from packages.agent_runtime.context_budget import (
    ApproxTokenEstimator,
    ContextBudgetConfig,
    ContextBudgetPolicy,
    ContextCategory,
)
from packages.core.errors.exceptions import AgentHubError
from packages.model_gateway.contracts import (
    AliyunDeepSeekRequestMode,
    ModelMessage,
    ModelRequest,
    ResolvedModelExecutionPlan,
)


def intent_request(plan: ResolvedModelExecutionPlan, instruction: str, text: str) -> ModelRequest:
    """Never classify a partly dropped goal or an incomplete label catalog."""
    if plan.fallbacks or plan.retry_policy.max_attempts != 1:
        raise ValueError("An intent request must use exactly one route and attempt")
    messages = (ModelMessage("system", instruction), ModelMessage("user", text))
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
        mode = AliyunDeepSeekRequestMode.SELECTOR_NON_THINKING
    return ModelRequest(
        messages=budget.messages,
        request_mode=mode,
        prefer_immediate_text=True,
        intent_classification=True,
    )
