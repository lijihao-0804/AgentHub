"""Provider-neutral contracts for the AgentHub model gateway."""

import unicodedata
from collections.abc import AsyncIterator, Mapping
from dataclasses import dataclass, field
from decimal import Decimal
from enum import StrEnum
from typing import Any, Literal, Protocol
from uuid import UUID

from packages.core.canonical.json_hash import canonical_json
from packages.core.execution_context.models import WorkspaceExecutionContext
from packages.model_gateway.context_metadata import (
    ContextMetadata,
    validate_context_metadata,
)
from packages.model_gateway.egress import ProviderEgressError, normalize_provider_base_url

MessageRole = Literal["system", "user", "assistant", "tool"]
PROVIDER_EGRESS_POLICY_VERSION = "provider_egress_v1"


def has_visible_content(text: str) -> bool:
    """Require a visible base without rewriting punctuation, emoji or combining text."""
    # Hangul fillers are letters and the blank Braille pattern is a symbol.
    return any(
        char not in "\u115f\u1160\u2800\u3164\uffa0" and unicodedata.category(char)[0] in "LNPS"
        for char in text
    )


def _tool_object(value: Mapping[str, Any]) -> dict[str, Any]:
    """Detach nested JSON without coercing a sequence of pairs or non-string keys."""
    if not isinstance(value, Mapping) or any(not isinstance(key, str) for key in value):
        raise TypeError("Expected a JSON object with string keys")

    def snapshot(item: Any) -> Any:
        if isinstance(item, Mapping):
            return _tool_object(item)
        if isinstance(item, (list, tuple)):
            return [snapshot(child) for child in item]
        return item

    return {key: snapshot(item) for key, item in value.items()}


@dataclass(frozen=True, slots=True)
class ModelMessage:
    """A provider-neutral chat message."""

    role: MessageRole
    content: str | None = None
    name: str | None = None
    tool_call_id: str | None = None
    tool_calls: tuple["ModelToolCall", ...] = field(default_factory=tuple)

    def __post_init__(self) -> None:
        if self.role == "tool" and not self.tool_call_id:
            raise ValueError("tool messages require tool_call_id")
        if self.role != "tool" and self.tool_call_id is not None:
            raise ValueError("tool_call_id is only valid for tool messages")
        calls = tuple(self.tool_calls)
        if any(not isinstance(call, ModelToolCall) for call in calls):
            raise TypeError("tool_calls must contain ModelToolCall values")
        object.__setattr__(self, "tool_calls", calls)


@dataclass(frozen=True, slots=True)
class ModelToolDefinition:
    """A provider-neutral tool declaration."""

    name: str
    parameters: Mapping[str, Any]
    description: str | None = None

    def __post_init__(self) -> None:
        # The schema owner can outlive admission and mutate nested properties.
        object.__setattr__(self, "parameters", _tool_object(self.parameters))

    def parameters_json(self) -> str:
        """Canonical schema text for budgeting and provider declarations."""
        return canonical_json(self.parameters)


@dataclass(frozen=True, slots=True)
class ModelToolCall:
    """A normalized tool call; provider IDs are protocol metadata only."""

    name: str
    arguments: Mapping[str, Any]
    provider_tool_call_id: str | None = None

    def __post_init__(self) -> None:
        # Detach SDK-owned containers. Keep plain JSON types for checkpoint replay.
        object.__setattr__(self, "arguments", _tool_object(self.arguments))

    def arguments_json(self) -> str:
        """Use the same replay text for context admission and provider requests."""
        return canonical_json(self.arguments)


@dataclass(frozen=True, slots=True)
class StructuredOutputSchema:
    """Optional JSON schema requested from a model."""

    name: str
    json_schema: Mapping[str, Any]
    strict: bool = True


@dataclass(frozen=True, slots=True)
class CapabilityRequirements:
    """Capabilities that a selected profile and its fallbacks must provide."""

    required: frozenset[str] = field(default_factory=frozenset)
    max_context_tokens: int | None = None

    def __post_init__(self) -> None:
        normalized = frozenset(self.required)
        if any(not capability or not isinstance(capability, str) for capability in normalized):
            raise ValueError("required capabilities must be non-empty strings")
        if self.max_context_tokens is not None and self.max_context_tokens <= 0:
            raise ValueError("max_context_tokens must be positive")
        object.__setattr__(self, "required", normalized)


@dataclass(frozen=True, slots=True)
class RetryPolicy:
    """A bounded request retry policy; resolved runtime snapshots own its future use."""

    max_attempts: int = 1

    def __post_init__(self) -> None:
        if not 1 <= self.max_attempts <= 5:
            raise ValueError("max_attempts must be between 1 and 5")


class AliyunDeepSeekRequestMode(StrEnum):
    """Per-request thinking mode for Aliyun DeepSeek routes."""

    PROVIDER_DEFAULT = "provider_default"
    NON_THINKING = "non_thinking"
    SELECTOR_NON_THINKING = "selector_non_thinking"


@dataclass(frozen=True, slots=True)
class ModelRequest:
    """Provider-neutral model input. Provider selection is server-side."""

    messages: tuple[ModelMessage, ...]
    tools: tuple[ModelToolDefinition, ...] = field(default_factory=tuple)
    response_schema: StructuredOutputSchema | None = None
    required_capabilities: CapabilityRequirements = field(default_factory=CapabilityRequirements)
    retry_policy: RetryPolicy = field(default_factory=RetryPolicy)
    request_mode: AliyunDeepSeekRequestMode = AliyunDeepSeekRequestMode.PROVIDER_DEFAULT
    prefer_immediate_text: bool = False
    prefer_balanced_text: bool = False
    # Optional offsets into the already admitted last user message. Internal
    # only: no duplicate plaintext, provider parameter or extra context.
    user_task_span: tuple[int, int] | None = field(default=None, repr=False)
    # A compaction retry may lose the referent of a complex follow-up.
    preserve_high_effort: bool = False
    # Server-only task metadata. Never infer this from message text or token limits.
    intent_classification: bool = field(default=False, kw_only=True)

    def __post_init__(self) -> None:
        messages = tuple(self.messages)
        tools = tuple(self.tools)
        if any(not isinstance(message, ModelMessage) for message in messages):
            raise TypeError("messages must contain ModelMessage values")
        if any(not isinstance(tool, ModelToolDefinition) for tool in tools):
            raise TypeError("tools must contain ModelToolDefinition values")
        if not isinstance(self.required_capabilities, CapabilityRequirements):
            raise TypeError("required_capabilities must be CapabilityRequirements")
        if not isinstance(self.retry_policy, RetryPolicy):
            raise TypeError("retry_policy must be RetryPolicy")
        if not isinstance(self.request_mode, AliyunDeepSeekRequestMode):
            raise TypeError("request_mode must be an AliyunDeepSeekRequestMode")
        if type(self.prefer_immediate_text) is not bool:
            raise TypeError("prefer_immediate_text must be a bool")
        if type(self.prefer_balanced_text) is not bool:
            raise TypeError("prefer_balanced_text must be a bool")
        span = self.user_task_span
        if type(self.preserve_high_effort) is not bool:
            raise TypeError("preserve_high_effort must be a bool")
        if type(self.intent_classification) is not bool:
            raise TypeError("intent_classification must be a bool")
        if span is not None and not (
            type(span) is tuple
            and len(span) == 2
            and all(type(value) is int for value in span)
            and messages
            and messages[-1].role == "user"
            and isinstance(messages[-1].content, str)
            and 0 <= span[0] < span[1] <= len(messages[-1].content)
        ):
            raise ValueError("invalid user task span")
        if self.prefer_immediate_text and self.prefer_balanced_text:
            raise ValueError(
                "prefer_immediate_text and prefer_balanced_text are mutually exclusive"
            )
        object.__setattr__(self, "messages", messages)
        object.__setattr__(self, "tools", tools)


@dataclass(frozen=True, slots=True)
class ModelUsage:
    input_tokens: int
    output_tokens: int
    total_tokens: int
    cached_tokens: int | None = None
    # An optional subset of output_tokens, never an additional charge.
    reasoning_tokens: int | None = None

    def __post_init__(self) -> None:
        values = (self.input_tokens, self.output_tokens, self.total_tokens)
        if any(type(value) is not int for value in values):
            raise ValueError("token counts must be integers")
        if any(value < 0 for value in values):
            raise ValueError("token counts must be non-negative")
        if self.cached_tokens is not None:
            if type(self.cached_tokens) is not int:
                raise ValueError("cached_tokens must be an integer")
            if self.cached_tokens < 0:
                raise ValueError("cached_tokens must be non-negative")
            if self.cached_tokens > self.input_tokens:
                raise ValueError("cached_tokens cannot exceed input_tokens")
        if self.reasoning_tokens is not None and (
            type(self.reasoning_tokens) is not int
            or not 0 <= self.reasoning_tokens <= self.output_tokens
        ):
            raise ValueError("reasoning_tokens must be an integer within output_tokens")

    @property
    def cache_hit_rate(self) -> float | None:
        """Fraction of input tokens served from provider prompt cache, if reported."""
        if self.cached_tokens is None or self.input_tokens <= 0:
            return None
        return round(self.cached_tokens / self.input_tokens, 4)


@dataclass(frozen=True, slots=True)
class CostEstimate:
    amount: Decimal
    currency: str
    is_estimate: bool = True

    def __post_init__(self) -> None:
        if self.amount < 0:
            raise ValueError("cost amount must be non-negative")
        if len(self.currency) != 3 or not self.currency.isalpha():
            raise ValueError("currency must be a three-letter code")
        object.__setattr__(self, "currency", self.currency.upper())


@dataclass(frozen=True, slots=True)
class ModelResponse:
    content: str
    provider: str
    model: str
    tool_calls: tuple[ModelToolCall, ...] = field(default_factory=tuple)
    finish_reason: str | None = None
    usage: ModelUsage | None = None
    cost_estimate: CostEstimate | None = None
    provider_response_id: str | None = None

    def __post_init__(self) -> None:
        calls = tuple(self.tool_calls)
        if any(not isinstance(call, ModelToolCall) for call in calls):
            raise TypeError("tool_calls must contain ModelToolCall values")
        object.__setattr__(self, "tool_calls", calls)


class ModelStreamEventType(StrEnum):
    MESSAGE_DELTA = "message.delta"
    TOOL_CALL_DELTA = "tool_call.delta"
    USAGE = "usage"
    COMPLETED = "completed"


@dataclass(frozen=True, slots=True)
class ModelToolCallDelta:
    index: int
    name: str | None = None
    arguments_delta: str = ""
    provider_tool_call_id: str | None = None

    def __post_init__(self) -> None:
        if self.index < 0:
            raise ValueError("tool call index must be non-negative")


@dataclass(frozen=True, slots=True)
class ModelStreamEvent:
    """Typed stream event with a single lifecycle event type."""

    event_type: ModelStreamEventType
    message_delta: str | None = None
    tool_call_delta: ModelToolCallDelta | None = None
    usage: ModelUsage | None = None
    response: ModelResponse | None = None

    def __post_init__(self) -> None:
        payloads = (
            self.message_delta is not None,
            self.tool_call_delta is not None,
            self.usage is not None,
            self.response is not None,
        )
        if sum(payloads) != 1:
            raise ValueError("stream events must contain exactly one payload")
        expected = {
            ModelStreamEventType.MESSAGE_DELTA: self.message_delta is not None,
            ModelStreamEventType.TOOL_CALL_DELTA: self.tool_call_delta is not None,
            ModelStreamEventType.USAGE: self.usage is not None,
            ModelStreamEventType.COMPLETED: self.response is not None,
        }
        if not expected[self.event_type]:
            raise ValueError("stream event payload does not match event_type")


_FIXED_REASONING_MODES = ("off", "low", "high")


@dataclass(frozen=True, slots=True)
class ModelCapabilities:
    """Server-owned profile declarations. Route support is checked separately."""

    tool_calling: bool = False
    streaming: bool = False
    structured_output: bool = False
    vision: bool = False
    max_context_tokens: int | None = None
    context_metadata: ContextMetadata | Mapping[str, Any] | None = field(
        default=None,
        metadata={"serialization_type": ContextMetadata},
    )
    aliyun_deepseek_non_thinking: bool = False
    explicit_prompt_cache: bool = False
    gateway_adapter: str | None = None
    reasoning_mode: str | None = None
    reasoning_modes: tuple[str, ...] = ()
    stream_usage: bool = True
    max_output_tokens: int | None = None

    def __post_init__(self) -> None:
        for name in (
            "tool_calling",
            "streaming",
            "structured_output",
            "vision",
            "aliyun_deepseek_non_thinking",
            "explicit_prompt_cache",
            "stream_usage",
        ):
            if type(getattr(self, name)) is not bool:
                raise ValueError(f"{name} must be a boolean")
        for name in ("max_context_tokens", "max_output_tokens"):
            limit = getattr(self, name)
            if limit is not None and (type(limit) is not int or limit <= 0):
                raise ValueError(f"{name} must be positive")
        if (
            self.max_output_tokens is not None
            and self.max_context_tokens is not None
            and self.max_output_tokens > self.max_context_tokens
        ):
            raise ValueError("max_output_tokens exceeds max_context_tokens")
        if self.gateway_adapter is not None and (
            type(self.gateway_adapter) is not str
            or self.gateway_adapter not in ("native", "litellm")
        ):
            raise ValueError("invalid gateway_adapter")
        # JSON snapshots (including Wiki plans) restore arrays as lists.
        if type(self.reasoning_modes) not in (list, tuple) or any(
            type(mode) is not str or mode not in _FIXED_REASONING_MODES
            for mode in self.reasoning_modes
        ):
            raise ValueError("invalid reasoning_modes")
        modes = tuple(self.reasoning_modes)
        if len(set(modes)) != len(modes):
            raise ValueError("duplicate reasoning_modes")
        object.__setattr__(self, "reasoning_modes", modes)
        mode = self.reasoning_mode
        if mode is not None and (type(mode) is not str or mode not in ("default", "auto", *modes)):
            raise ValueError("invalid or undeclared reasoning_mode")
        try:
            metadata = validate_context_metadata(
                self.context_metadata,
                max_context_tokens=self.max_context_tokens,
                output_allowance=self.max_output_tokens,
            )
        except ValueError as error:
            raise ValueError(f"invalid context_metadata: {error}") from None
        object.__setattr__(self, "context_metadata", metadata)


@dataclass(frozen=True, slots=True)
class ProviderEgress:
    """The non-secret provider endpoint policy frozen with a model profile.

    Under ``provider_egress_v1``, ``base_url=None`` selects the fixed builtin
    endpoint owned by that policy for the profile's provider. It never means
    "let the SDK or an environment variable choose a route". The provider
    identity remains a separate binding check, so unknown providers do not gain
    a transport path from this policy. Changing a builtin endpoint requires a
    new policy version.
    """

    policy_version: str
    base_url: str | None

    def __post_init__(self) -> None:
        if self.policy_version != PROVIDER_EGRESS_POLICY_VERSION:
            raise ValueError("unsupported provider egress policy version")
        try:
            normalized = normalize_provider_base_url(self.base_url)
        except ProviderEgressError:
            raise ValueError("invalid provider egress base URL") from None
        object.__setattr__(self, "base_url", normalized)


@dataclass(frozen=True, slots=True)
class ResolvedModelExecutionProfile:
    """The non-secret model identity frozen into an immutable AgentVersion."""

    id: UUID
    workspace_id: UUID
    provider_credential_id: UUID
    provider: str
    model: str
    temperature: Decimal
    max_tokens: int
    timeout_seconds: Decimal
    capabilities: ModelCapabilities
    # ``None`` is reserved for snapshots published before provider egress was
    # versioned. A new snapshot with no explicit credential URL carries an
    # explicit ``ProviderEgress(base_url=None)``, meaning the fixed endpoint
    # assigned to the frozen provider by that policy version.
    provider_egress: ProviderEgress | Mapping[str, Any] | None = None

    def __post_init__(self) -> None:
        if self.provider_egress is None:
            return
        if isinstance(self.provider_egress, ProviderEgress):
            return
        if not isinstance(self.provider_egress, Mapping):
            raise ValueError("provider_egress must be a mapping or ProviderEgress")
        if set(self.provider_egress) != {"policy_version", "base_url"}:
            raise ValueError("provider_egress has invalid fields")
        try:
            provider_egress = ProviderEgress(
                policy_version=self.provider_egress["policy_version"],
                base_url=self.provider_egress["base_url"],
            )
        except (KeyError, TypeError, ValueError):
            raise ValueError("invalid provider_egress") from None
        object.__setattr__(self, "provider_egress", provider_egress)


@dataclass(frozen=True, slots=True)
class ResolvedModelExecutionPlan:
    """A published model chain plus the retry policy frozen with that chain."""

    primary: ResolvedModelExecutionProfile
    fallbacks: tuple[ResolvedModelExecutionProfile, ...] = field(default_factory=tuple)
    retry_policy: RetryPolicy = field(default_factory=RetryPolicy)

    @property
    def chain(self) -> tuple[ResolvedModelExecutionProfile, ...]:
        return (self.primary, *self.fallbacks)


class ModelHealthStatus(StrEnum):
    HEALTHY = "healthy"
    DEGRADED = "degraded"
    UNAVAILABLE = "unavailable"


@dataclass(frozen=True, slots=True)
class ModelHealthResult:
    status: ModelHealthStatus
    failure_code: str | None = None


class ResolvedModelGenerator(Protocol):
    async def generate_resolved(
        self,
        context: WorkspaceExecutionContext,
        plan: ResolvedModelExecutionPlan,
        request: ModelRequest,
    ) -> ModelResponse: ...


class ModelGateway(ResolvedModelGenerator, Protocol):
    async def generate(
        self,
        context: WorkspaceExecutionContext,
        model_profile_id: UUID,
        request: ModelRequest,
    ) -> ModelResponse: ...

    def stream(
        self,
        context: WorkspaceExecutionContext,
        model_profile_id: UUID,
        request: ModelRequest,
    ) -> AsyncIterator[ModelStreamEvent]: ...

    def stream_resolved(
        self,
        context: WorkspaceExecutionContext,
        plan: ResolvedModelExecutionPlan,
        request: ModelRequest,
    ) -> AsyncIterator[ModelStreamEvent]: ...

    async def health(
        self,
        context: WorkspaceExecutionContext,
        model_profile_id: UUID,
    ) -> ModelHealthResult: ...

    async def capabilities(
        self,
        context: WorkspaceExecutionContext,
        model_profile_id: UUID,
    ) -> ModelCapabilities: ...


__all__ = [
    "AliyunDeepSeekRequestMode",
    "CapabilityRequirements",
    "ContextMetadata",
    "CostEstimate",
    "MessageRole",
    "ModelCapabilities",
    "ModelGateway",
    "ModelHealthResult",
    "ModelHealthStatus",
    "ModelMessage",
    "ModelRequest",
    "ModelResponse",
    "ResolvedModelExecutionPlan",
    "ResolvedModelExecutionProfile",
    "ResolvedModelGenerator",
    "ModelStreamEvent",
    "ModelStreamEventType",
    "ModelToolCall",
    "ModelToolCallDelta",
    "ModelToolDefinition",
    "ModelUsage",
    "PROVIDER_EGRESS_POLICY_VERSION",
    "ProviderEgress",
    "RetryPolicy",
    "StructuredOutputSchema",
    "has_visible_content",
]
