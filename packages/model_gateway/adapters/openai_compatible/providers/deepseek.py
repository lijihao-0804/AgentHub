"""Official DeepSeek Flash text-stream preferences."""

from typing import Any

from packages.model_gateway.contracts import ModelRequest
from packages.model_gateway.egress import effective_provider_base_url

_FLASH_URLS = ("https://api.deepseek.com", "https://api.deepseek.com/v1")


def flash_modes(model: str, base_url: str | None) -> dict[str, dict[str, Any]]:
    if base_url is None:
        base_url = effective_provider_base_url("deepseek", None)
    if model != "deepseek-flash" or base_url not in _FLASH_URLS:
        return {}
    return {
        "off": {"thinking": {"type": "disabled"}},
        "low": {"reasoning_effort": "low"},
        "high": {"reasoning_effort": "high"},
    }


def flash_text_options(model: str, base_url: str | None, request: ModelRequest) -> dict[str, Any]:
    if (
        not (request.prefer_immediate_text or request.prefer_balanced_text)
        or model != "deepseek-flash"
        or base_url not in _FLASH_URLS
        or request.tools
        or request.response_schema is not None
        or request.required_capabilities.required.intersection(
            {"tool_calling", "structured_output"}
        )
        or any(m.role == "tool" or m.tool_calls for m in request.messages)
    ):
        return {}
    if request.prefer_immediate_text:
        return {"thinking": {"type": "disabled"}}
    return {"reasoning_effort": "low"}
