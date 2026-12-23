"""Offline synthetic receipts for the native adapter."""

from decimal import Decimal, localcontext
from types import SimpleNamespace

import pytest

from packages.model_gateway.adapters.openai_compatible.usage import estimate_cost, normalize_usage
from packages.model_gateway.contracts import CostEstimate, ModelUsage

BEIJING = "https://dashscope.aliyuncs.com/compatible-mode/v1"
WORKSPACE = "https://workspace.cn-beijing.maas.aliyuncs.com/compatible-mode/v1"
FLASH = "deepseek-v4.1-flash-1017"


@pytest.mark.parametrize(
    "raw",
    [
        None,
        {},
        {"prompt_tokens": 3},
        {"prompt_tokens": 3, "output_tokens": 2},
        {"input_tokens": 3, "completion_tokens": 2},
        {"completion_tokens": 0},
        {"prompt_tokens": False, "completion_tokens": 2},
        {"prompt_tokens": 3, "completion_tokens": -1},
        {"prompt_tokens": "3", "completion_tokens": 0},
        {"prompt_tokens": 3, "completion_tokens": 1, "total_tokens": 4.0},
        {"prompt_tokens": 3, "completion_tokens": 1, "total_tokens": 3},
        {"prompt_tokens": 3, "completion_tokens": 1, "input_tokens": 4},
    ],
)
def test_incomplete_or_conflicting_usage(raw):
    assert normalize_usage(raw) is None


@pytest.mark.parametrize(
    ("details", "hits"),
    [
        ({}, None),
        ({"prompt_tokens_details": {"cached_tokens": 0}}, 0),
        ({"prompt_tokens_details": SimpleNamespace(cached_tokens=7)}, 7),
        ({"cache_read_input_tokens": 5}, 5),
        ({"prompt_cache_hit_tokens": 6, "prompt_cache_miss_tokens": 4}, 6),
        ({"prompt_cache_hit_tokens": 6, "prompt_cache_miss_tokens": 5}, None),
        ({"prompt_cache_hit_tokens": 0, "cache_read_input_tokens": 1}, None),
        ({"prompt_cache_hit_tokens": True}, None),
        ({"prompt_cache_hit_tokens": 11}, None),
        ({"prompt_cache_hit_tokens": -1}, None),
        ({"prompt_cache_miss_tokens": 2}, None),
    ],
)
def test_cache_evidence(details, hits):
    raw = SimpleNamespace(prompt_tokens=10, completion_tokens=2, **details)
    assert normalize_usage(raw) == ModelUsage(10, 2, 12, hits)


def test_openai_input_details_do_not_double_count_reasoning():
    raw = {
        "input_tokens": 10,
        "output_tokens": 3,
        "input_tokens_details": {"cached_tokens": 4},
        "output_tokens_details": {"reasoning_tokens": 2},
    }
    assert normalize_usage(raw) == ModelUsage(10, 3, 13, 4)


def _cost(provider, url, model, usage):
    return estimate_cost(
        SimpleNamespace(model=model),
        SimpleNamespace(provider=provider, base_url=url),
        usage,
    )


@pytest.mark.parametrize("url", [BEIJING, WORKSPACE + "/"])
def test_beijing_peak_cache_discount(url):
    with localcontext() as ctx:
        ctx.prec = 2
        for hits, amount in [(0, "0.000036"), (6, "0.0000252"), (10, "0.000018")]:
            cost = _cost("openai_compatible", url, "openai/" + FLASH, ModelUsage(10, 2, 12, hits))
            assert cost == CostEstimate(Decimal(amount), "CNY", is_estimate=True)
    for usage in (None, ModelUsage(10, 2, 12), ModelUsage(10, 2, 13, 0)):
        assert _cost("openai-compatible", url, FLASH, usage) is None


@pytest.mark.parametrize("url", [None, "https://api.deepseek.com/v1/"])
def test_deepseek_frozen_upper_estimate_preserves_cache_hits(url):
    usage = ModelUsage(10, 2, 12, 6)
    assert _cost("deepseek", url, "deepseek/deepseek-flash", usage) == CostEstimate(
        Decimal("0.000036"), "CNY"
    )
    assert usage.cached_tokens == 6


def test_beijing_voice_rates_and_tier():
    assert _cost(
        "openai-compatible", WORKSPACE, "deepseek-v4.1-flash-1214", ModelUsage(10, 2, 12)
    ) == CostEstimate(Decimal("0.000036"), "CNY")
    assert _cost(
        "openai-compatible", BEIJING, "qwen-flash", ModelUsage(128000, 1, 128001)
    ) == CostEstimate(Decimal("0.0192015"), "CNY")
    assert _cost("openai-compatible", BEIJING, "qwen-flash", ModelUsage(128001, 0, 128001)) is None


@pytest.mark.parametrize(
    ("provider", "url", "model"),
    [
        ("openai", None, "gpt-4o-mini"),
        ("openai-compatible", None, FLASH),
        ("openai-compatible", BEIJING, "deepseek-flash"),
        ("openai-compatible", BEIJING, "auto/" + FLASH),
        ("openai-compatible", BEIJING + "?other=1", FLASH),
        ("openai-compatible", BEIJING.replace("https:", "http:"), FLASH),
        ("openai-compatible", BEIJING.replace(".com", ".com.invalid"), FLASH),
        ("openai-compatible", WORKSPACE.replace("beijing", "shanghai"), FLASH),
        ("openai-compatible", WORKSPACE.replace(".com/", ".com:443/"), FLASH),
        ("openai-compatible", WORKSPACE + "//", FLASH),
        ("openai-compatible", WORKSPACE.replace("workspace", "user@workspace"), FLASH),
        ("deepseek", "https://api.deepseek.com.example/v1", "deepseek-flash"),
        ("deepseek", "https://api.deepseek.com/proxy", "deepseek-flash"),
        ("deepseek", None, FLASH),
    ],
)
def test_unpriced_routes(provider, url, model):
    assert _cost(provider, url, model, ModelUsage(10, 2, 12, 1)) is None
