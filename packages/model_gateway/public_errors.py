"""Safe application errors for synchronous model consumers."""

from packages.core.errors.exceptions import AgentHubError
from packages.core.http.quota import QuotaError
from packages.model_gateway.errors import (
    EmptyModelResponseError,
    ModelGatewayError,
    ModelGatewayErrorCode,
)
from packages.model_gateway.run_budget_adapter import ModelAttemptBudgetError

_QUOTA_CODES = frozenset(
    {
        "RATE_LIMITED",
        "WORKSPACE_COST_LIMIT",
        "WORKSPACE_QUOTA_UNAVAILABLE",
        "WORKSPACE_SCOPE_INVALID",
        "WORKSPACE_BOUND_UNAVAILABLE",
    }
)


def unknown_model_outcome() -> AgentHubError:
    return AgentHubError(
        "UNKNOWN_OUTCOME",
        "The model request outcome is unknown. Reconcile it before sending another request.",
        409,
    )


def public_model_error(
    error: Exception, *, invalid_response_code: str = "MODEL_BAD_RESPONSE"
) -> AgentHubError:
    """Never forward arbitrary attempt codes, exception text or upstream headers."""
    if isinstance(error, (ModelAttemptBudgetError, QuotaError)):
        if error.code == "UNKNOWN_OUTCOME":
            return unknown_model_outcome()
        if isinstance(error.code, str) and error.code in _QUOTA_CODES:
            return QuotaError(error.code)
        return QuotaError()

    if isinstance(error, ModelGatewayError) and isinstance(error.code, ModelGatewayErrorCode):
        if error.code in {
            ModelGatewayErrorCode.MODEL_PROFILE_DISABLED,
            ModelGatewayErrorCode.MODEL_CAPABILITY_MISMATCH,
        }:
            return AgentHubError(
                error.code.value, "The selected model profile cannot serve this request.", 422
            )
        if error.code == ModelGatewayErrorCode.MODEL_BAD_RESPONSE:
            message = "The model returned an invalid response."
            if isinstance(error, EmptyModelResponseError):
                message = (
                    "The model reached its output limit without visible content."
                    if error.output_limit_reached
                    else "The model returned no visible content."
                )
            return AgentHubError(invalid_response_code, message, 502)
        return AgentHubError(error.code.value, "The model provider is unavailable.", 503)
    return AgentHubError("MODEL_PROVIDER_UNAVAILABLE", "The model provider is unavailable.", 503)
