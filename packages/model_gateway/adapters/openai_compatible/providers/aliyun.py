"""Aliyun DeepSeek modes, evaluated against the actual attempt's route."""

from collections.abc import Mapping
from urllib.parse import urlsplit

from packages.model_gateway.contracts import AliyunDeepSeekRequestMode, ModelCapabilities
from packages.model_gateway.errors import ModelGatewayError, ModelGatewayErrorCode
from packages.model_gateway.models import ModelProfile

_SNAPSHOTS = frozenset({"deepseek-v4.1-flash-1017", "deepseek-v4.1-flash-1214"})
_BEIJING_SUFFIX = ".cn-beijing.maas.aliyuncs.com"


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
