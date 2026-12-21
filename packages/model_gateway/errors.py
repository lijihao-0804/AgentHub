"""Safe, provider-independent model gateway errors."""

import math
from enum import StrEnum
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from packages.model_gateway.contracts import ModelResponse


MAX_RETRY_AFTER_SECONDS = 60.0


class ModelGatewayErrorCode(StrEnum):
    MODEL_CONTEXT_LENGTH_EXCEEDED = "MODEL_CONTEXT_LENGTH_EXCEEDED"
    MODEL_TIMEOUT = "MODEL_TIMEOUT"
    MODEL_RATE_LIMITED = "MODEL_RATE_LIMITED"
    MODEL_AUTH_FAILED = "MODEL_AUTH_FAILED"
    MODEL_PROVIDER_UNAVAILABLE = "MODEL_PROVIDER_UNAVAILABLE"
    MODEL_BAD_RESPONSE = "MODEL_BAD_RESPONSE"
    MODEL_CAPABILITY_MISMATCH = "MODEL_CAPABILITY_MISMATCH"
    MODEL_PROFILE_DISABLED = "MODEL_PROFILE_DISABLED"
    MODEL_STREAM_INTERRUPTED = "MODEL_STREAM_INTERRUPTED"
    MODEL_TARGET_FORBIDDEN = "MODEL_TARGET_FORBIDDEN"
    AGENT_VERSION_MODEL_BINDING_INVALID = "AGENT_VERSION_MODEL_BINDING_INVALID"


_SAFE_MESSAGES = {
    ModelGatewayErrorCode.MODEL_CONTEXT_LENGTH_EXCEEDED: (
        "The request exceeds the model context limit."
    ),
    ModelGatewayErrorCode.MODEL_TIMEOUT: "The model request timed out.",
    ModelGatewayErrorCode.MODEL_RATE_LIMITED: "The model provider rate-limited the request.",
    ModelGatewayErrorCode.MODEL_AUTH_FAILED: "The model provider rejected authentication.",
    ModelGatewayErrorCode.MODEL_PROVIDER_UNAVAILABLE: "The model provider is unavailable.",
    ModelGatewayErrorCode.MODEL_BAD_RESPONSE: "The model provider returned an invalid response.",
    ModelGatewayErrorCode.MODEL_CAPABILITY_MISMATCH: (
        "The model profile lacks a required capability."
    ),
    ModelGatewayErrorCode.MODEL_PROFILE_DISABLED: "The model profile is disabled.",
    ModelGatewayErrorCode.MODEL_STREAM_INTERRUPTED: "The model stream was interrupted.",
    ModelGatewayErrorCode.MODEL_TARGET_FORBIDDEN: "The model provider destination was refused.",
    ModelGatewayErrorCode.AGENT_VERSION_MODEL_BINDING_INVALID: (
        "The published model binding is invalid."
    ),
}


class ModelGatewayError(Exception):
    """An error safe to cross the application boundary."""

    def __init__(
        self,
        code: ModelGatewayErrorCode,
        *,
        retryable: bool = False,
        message: str | None = None,
        retry_after_seconds: float | None = None,
    ) -> None:
        self.code = code
        self.retryable = retryable
        self.message = message or _SAFE_MESSAGES[code]
        self.retry_after_seconds = (
            min(retry_after_seconds, MAX_RETRY_AFTER_SECONDS)
            if isinstance(retry_after_seconds, (int, float))
            and not isinstance(retry_after_seconds, bool)
            and retry_after_seconds >= 0
            and (isinstance(retry_after_seconds, int) or math.isfinite(retry_after_seconds))
            else None
        )
        super().__init__(self.message)


class EmptyModelResponseError(ModelGatewayError):
    """A completed call with neither visible text nor tool calls."""

    def __init__(
        self, *, output_limit_reached: bool, response: "ModelResponse | None" = None
    ) -> None:
        super().__init__(ModelGatewayErrorCode.MODEL_BAD_RESPONSE)
        self.output_limit_reached = output_limit_reached
        self.response = response


__all__ = ["EmptyModelResponseError", "ModelGatewayError", "ModelGatewayErrorCode"]
