"""Official DeepSeek Flash text-stream preferences."""

from typing import Any

from packages.model_gateway.contracts import ModelRequest


def flash_text_options(model: str, base_url: str | None, request: ModelRequest) -> dict[str, Any]:
    if (
        not (request.prefer_immediate_text or request.prefer_balanced_text)
        or model != "deepseek-flash"
        or base_url not in ("https://api.deepseek.com", "https://api.deepseek.com/v1")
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
