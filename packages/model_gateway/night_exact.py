"""Offline C3: accept a typed witness only through the trusted server verifier."""

from collections.abc import Callable
from dataclasses import dataclass, field, replace
from fractions import Fraction
from typing import Literal

from packages.model_gateway.contracts import (
    AliyunDeepSeekRequestMode,
    ModelRequest,
    ResolvedModelExecutionProfile,
)


@dataclass(frozen=True, slots=True)
class Calculation:
    source: Literal["expression", "binary", "dimension"]
    value: Fraction = field(repr=False)
    unit: str
    result_only: bool

    def canonical(self) -> str | None:
        """No floating-point rounding. Abstain outside 12 integral and 8 decimal places."""
        if type(self.value) is not Fraction or abs(self.value) >= 10**12:
            return None
        scaled = self.value * 10**8
        if scaled.denominator != 1:
            return None
        whole, decimal = divmod(abs(scaled.numerator), 10**8)
        number = f"{whole}.{decimal:08d}".rstrip("0").rstrip(".")
        if self.value < 0:
            number = "-" + number
        return number + (" " + self.unit if self.unit else "")


@dataclass(frozen=True, slots=True)
class Attestation:
    """Invocation-local binding, never accepted from request JSON or model output."""

    request: ModelRequest = field(repr=False)
    calculation: Calculation = field(repr=False)


def select_profile(
    profile: ResolvedModelExecutionProfile,
    request: ModelRequest,
    *,
    verify: Callable[[ModelRequest], Attestation | None],
    reduce_budget: bool,
) -> ResolvedModelExecutionProfile:
    caps = profile.capabilities
    if (
        profile.provider != "openai-compatible"
        or profile.model != "deepseek-v4.1-flash-1214"
        or caps.gateway_adapter != "native"
        or caps.reasoning_mode != "auto"
        or "off" not in caps.reasoning_modes
        or request.request_mode is not AliyunDeepSeekRequestMode.PROVIDER_DEFAULT
        or request.preserve_high_effort
        or request.intent_classification
        or request.required_capabilities.required
        or request.tools
        or request.response_schema is not None
        or request.retry_policy.max_attempts != 1
        or request.user_task_span is None
        or tuple(m.role for m in request.messages) != ("system", "user")
        or any(m.tool_calls or m.tool_call_id or m.name for m in request.messages)
    ):
        return profile
    proof = verify(request)
    if type(proof) is not Attestation or proof.request is not request:
        return profile
    fact = proof.calculation
    if (
        type(fact) is not Calculation
        or fact.source not in ("expression", "binary", "dimension")
        or type(fact.unit) is not str
        or bool(fact.unit) != (fact.source == "dimension")
        or type(fact.result_only) is not bool
        or fact.canonical() is None
    ):
        return profile
    cap = profile.max_tokens
    if reduce_budget is True and fact.result_only:
        cap = min(cap, 96)
    return replace(profile, max_tokens=cap, capabilities=replace(caps, reasoning_mode="off"))
