"""Pure route capabilities and wire fields shared by both gateway transports.

Do not import a transport here. Publication, fallback and sampling must resolve
the same provider options even if no adapter has been loaded.
"""

import re
from collections.abc import Mapping
from typing import Any
from urllib.parse import urlsplit

from packages.model_gateway.contracts import (
    AliyunDeepSeekRequestMode,
    ModelCapabilities,
    ModelRequest,
)
from packages.model_gateway.egress import effective_provider_base_url
from packages.model_gateway.errors import ModelGatewayError, ModelGatewayErrorCode
from packages.model_gateway.models import ModelProfile

_SNAPSHOTS = frozenset({"deepseek-v4.1-flash-1017", "deepseek-v4.1-flash-1214"})
_BEIJING_SUFFIX = ".cn-beijing.maas.aliyuncs.com"
_FIXED_ENDPOINT = re.compile(
    r"https://[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.cn-beijing\.maas\.aliyuncs\.com"
    r"/compatible-mode/v1/?"
)


def beijing_modes(model: str, base_url: str | None) -> dict[str, dict[str, bool | str]]:
    """Verified request fields only. No claim about internal compute allocation."""
    if model == "deepseek-v4.1-flash-1214" and _FIXED_ENDPOINT.fullmatch(base_url or ""):
        return {
            "off": {"enable_thinking": False},
            "low": {"enable_thinking": True, "reasoning_effort": "low"},
            "high": {"enable_thinking": True, "reasoning_effort": "high"},
        }
    return {}


def _beijing_endpoint(base_url: str | None) -> bool:
    if not base_url:
        return False
    try:
        parsed = urlsplit(base_url)
        hostname = parsed.hostname
        port = parsed.port
    except ValueError:
        return False
    return (
        parsed.scheme == "https"
        and hostname is not None
        and hostname.endswith(_BEIJING_SUFFIX)
        and len(hostname) > len(_BEIJING_SUFFIX)
        and port is None
        and parsed.username is None
        and parsed.password is None
        and parsed.path.rstrip("/") == "/compatible-mode/v1"
        and not parsed.query
        and not parsed.fragment
    )


def aliyun_options(
    profile: ModelProfile,
    provider: str,
    base_url: str | None,
    mode: AliyunDeepSeekRequestMode,
) -> dict[str, bool]:
    # Check configured snapshot IDs before any router prefix normalization.
    if mode is AliyunDeepSeekRequestMode.SELECTOR_NON_THINKING:
        caps = profile.capabilities
        opted_in = (
            caps.aliyun_deepseek_non_thinking
            if isinstance(caps, ModelCapabilities)
            else isinstance(caps, Mapping) and caps.get("aliyun_deepseek_non_thinking") is True
        )
        if (
            provider != "openai-compatible"
            or (profile.model != "deepseek-v4.1-flash" and profile.model not in _SNAPSHOTS)
            or not base_url
            or not opted_in
        ):
            return {}
    elif (
        mode is not AliyunDeepSeekRequestMode.NON_THINKING
        or provider != "openai-compatible"
        or profile.model not in _SNAPSHOTS
        or not _beijing_endpoint(base_url)
    ):
        raise ModelGatewayError(ModelGatewayErrorCode.MODEL_CAPABILITY_MISMATCH)
    return {"enable_thinking": False}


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


_EFFORT = frozenset({"o3", "o3-mini", "o4-mini", "gpt-5", "gpt-5-mini", "gpt-5-nano"})
_WITH_NONE = frozenset({"gpt-5.1", "gpt-5.2"})


def openai_modes(model: str, base_url: str | None) -> dict[str, dict[str, str]]:
    if base_url not in (None, "https://api.openai.com/v1", "https://api.openai.com/v1/"):
        return {}
    if model not in _EFFORT and model not in _WITH_NONE:
        return {}
    modes = {effort: {"reasoning_effort": effort} for effort in ("low", "high")}
    if model in _WITH_NONE:
        modes["off"] = {"reasoning_effort": "none"}
    return modes
