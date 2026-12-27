"""Native token receipts and offline peak CNY estimates, never provider invoices."""

from __future__ import annotations

import re
from dataclasses import dataclass
from decimal import Decimal, localcontext
from typing import Any

from packages.core.canonical.json_hash import canonical_json_hash
from packages.model_gateway.adapters.common.codec import _value
from packages.model_gateway.contracts import CostEstimate, ModelUsage
from packages.model_gateway.egress import ProviderEgressError, effective_provider_base_url
from packages.model_gateway.models import ModelProfile, ProviderCredential
from packages.model_gateway.timing import record_native_price


def _count(value: Any) -> int | None:
    return value if type(value) is int and value >= 0 else None


def _cache_hits(raw: Any, inputs: int) -> int | None:
    """A bad optional breakdown invalidates the discount, not the token totals."""
    hits = None
    for value in (
        _value(_value(raw, "prompt_tokens_details"), "cached_tokens"),
        _value(_value(raw, "input_tokens_details"), "cached_tokens"),
        _value(raw, "prompt_cache_hit_tokens"),
        _value(raw, "cache_read_input_tokens"),
    ):
        if value is None:
            continue
        count = _count(value)
        if count is None or count > inputs or (hits is not None and hits != count):
            return None
        hits = count
    misses = _value(raw, "prompt_cache_miss_tokens")
    if misses is not None and (hits is None or _count(misses) != inputs - hits):
        return None
    return hits


def _reasoning(raw: Any, outputs: int) -> int | None:
    reported = None
    for value in (
        _value(_value(raw, "completion_tokens_details"), "reasoning_tokens"),
        _value(_value(raw, "output_tokens_details"), "reasoning_tokens"),
        _value(raw, "reasoning_tokens"),
    ):
        if value is None:
            continue
        count = _count(value)
        if count is None or count > outputs or (reported is not None and count != reported):
            return None
        reported = count
    return reported


def normalize_usage(raw: Any) -> ModelUsage | None:
    """Accept Chat Completions or input/output counters, never guess a missing side."""
    prompt = _value(raw, "prompt_tokens")
    completion = _value(raw, "completion_tokens")
    if prompt is None and completion is None:
        prompt = _value(raw, "input_tokens")
        completion = _value(raw, "output_tokens")
    inputs = _count(prompt)
    outputs = _count(completion)
    if inputs is None or outputs is None:
        return None
    total = inputs + outputs
    for key, expected in (
        ("input_tokens", inputs),
        ("output_tokens", outputs),
        ("total_tokens", total),
    ):
        reported = _value(raw, key)
        if reported is not None and _count(reported) != expected:
            return None
    return ModelUsage(inputs, outputs, total, _cache_hits(raw, inputs), _reasoning(raw, outputs))


@dataclass(frozen=True, slots=True)
class _PeakRates:
    # CNY per million. Without a verified discount we use the uncached upper estimate.
    source: str
    input: Decimal
    output: Decimal
    cached: Decimal | None = None
    max_input: int | None = None


# https://api-docs.deepseek.com/zh-cn/quick_start/pricing/ (peak, official API only).
# Historical benchmark reservations and published PricingSnapshots are independent.
_DEEPSEEK_FLASH = _PeakRates("deepseek_official", Decimal("2"), Decimal("8"), Decimal("0.04"))
_BEIJING = {
    # benchmarks/evaluation/experiments/support_refund_rag/pricing-frozen.json
    "deepseek-v4.1-flash-1017": _PeakRates(
        "aliyun_beijing", Decimal("2"), Decimal("8"), Decimal("0.2")
    ),
    # packages/voice/{contracts,profile}.py, first verified Qwen tier only.
    "deepseek-v4.1-flash-1214": _PeakRates("aliyun_beijing", Decimal("2"), Decimal("8")),
    "qwen-flash": _PeakRates("aliyun_beijing", Decimal("0.15"), Decimal("1.5"), max_input=128_000),
}
_BEIJING_URL = re.compile(
    r"https://(?:dashscope\.aliyuncs\.com|"
    r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.cn-beijing\.maas\.aliyuncs\.com)"
    r"/compatible-mode/v1"
)


def _rates(profile: ModelProfile, credential: ProviderCredential) -> _PeakRates | None:
    provider = credential.provider.strip().lower().replace("_", "-")
    try:
        url = effective_provider_base_url(provider, credential.base_url)
    except ProviderEgressError:
        return None
    # Egress canonicalizes default ports and repeated trailing slashes. Only the
    # documented endpoint spelling (with one optional slash) has a frozen tariff.
    if credential.base_url is not None and credential.base_url not in (url, url + "/"):
        return None
    if provider == "deepseek" and url in {
        "https://api.deepseek.com",
        "https://api.deepseek.com/v1",
    }:
        return (
            _DEEPSEEK_FLASH if profile.model.removeprefix("deepseek/") == "deepseek-flash" else None
        )
    if provider == "openai-compatible" and _BEIJING_URL.fullmatch(url):
        return _BEIJING.get(profile.model.removeprefix("openai/"))
    return None


def _snapshot(model: str, rates: _PeakRates) -> dict[str, Any]:
    # Only allowlisted model names get here. Never project an endpoint or a tenant ID.
    data = {
        "schema_version": 1,
        "source": rates.source,
        "tier": "peak",
        "model": model.split("/")[-1],
        "currency": "CNY",
        "input_price_per_1m": str(rates.input),
        "cached_input_price_per_1m": str(rates.cached) if rates.cached is not None else None,
        "output_price_per_1m": str(rates.output),
        "max_input_tokens": rates.max_input,
    }
    return {**data, "pricing_signature": canonical_json_hash(data)}


def pricing_snapshot(
    profile: ModelProfile, credential: ProviderCredential
) -> dict[str, Any] | None:
    """Return the local reference tariff, never a replacement for an experiment's frozen price."""
    rates = _rates(profile, credential)
    return _snapshot(profile.model, rates) if rates is not None else None


def _quote(
    rates: _PeakRates | None, usage: ModelUsage | None
) -> tuple[Decimal, Decimal | None] | None:
    if usage is None or usage.total_tokens != usage.input_tokens + usage.output_tokens:
        return None
    if rates is None or (rates.max_input is not None and usage.input_tokens > rates.max_input):
        return None
    with localcontext() as ctx:
        ctx.prec = max(28, Decimal(usage.total_tokens).adjusted() + 6)
        full = (usage.input_tokens * rates.input + usage.output_tokens * rates.output) / 1_000_000
        if rates.cached is not None and usage.cached_tokens is not None:
            savings = usage.cached_tokens * (rates.input - rates.cached) / 1_000_000
            return full - savings, savings
        return full, None


def estimate_cache_savings(
    profile: ModelProfile, credential: ProviderCredential, usage: ModelUsage | None
) -> Decimal | None:
    """CNY saved versus the same attempt with no cache reads, when evidenced."""
    quote = _quote(_rates(profile, credential), usage)
    return quote[1] if quote is not None else None


def estimate_cost(
    profile: ModelProfile, credential: ProviderCredential, usage: ModelUsage | None
) -> CostEstimate | None:
    if usage is None:
        return None
    rates = _rates(profile, credential)
    quote = _quote(rates, usage)
    if rates is None or quote is None:
        return None
    amount, savings = quote
    record_native_price(_snapshot(profile.model, rates)["pricing_signature"], amount, savings)
    return CostEstimate(amount, "CNY", is_estimate=True)
