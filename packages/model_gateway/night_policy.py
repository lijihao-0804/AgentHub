"""Opt-in DEV policy. No imports from application code and no production registration."""

import re
from dataclasses import replace

from packages.model_gateway.contracts import ModelRequest, ResolvedModelExecutionProfile
from packages.model_gateway.effort import choose_effort


def checked_profile(
    profile: ResolvedModelExecutionProfile,
    request: ModelRequest,
    *,
    checked_integer: bool,
    mode: str = "off",
) -> ResolvedModelExecutionProfile:
    """Only the caller's closed arithmetic parser may attest the supplied answer."""
    if mode not in ("off", "low"):
        raise ValueError("unsupported experimental mode")
    caps = profile.capabilities
    if (
        checked_integer is not True
        or profile.provider != "openai-compatible"
        or profile.model != "deepseek-v4.1-flash-1214"
        or caps.gateway_adapter != "native"
        or caps.reasoning_mode != "auto"
        or mode not in caps.reasoning_modes
        or request.preserve_high_effort
        or request.intent_classification
        or request.user_task_span is None
        or tuple(m.role for m in request.messages) != ("system", "user")
        or choose_effort(request) not in ("low", "high")
    ):
        return profile
    return replace(profile, capabilities=replace(caps, reasoning_mode=mode))


# A rate applied across several quantities. Deliberately restricted to direct,
# unquoted first-turn computations. Do not interpret text as a mode command.
_QUANTITY = re.compile(
    r"(?:[0-9]+(?:[.][0-9]+)?|[零一二三四五六七八九十百千万两]+)(?=[\u4e00-\u9fff])"
)


def rate_computation(text: str) -> bool:
    return (
        len(text) <= 120
        and re.fullmatch(r"[\u4e00-\u9fff0-9.，,。？? ]+", text) is not None
        and not re.search(r"不要|不用|无需|提示|改口|改成|不是|只给线索|直接说结论|例如|引用", text)
        and "每" in text
        and len(_QUANTITY.findall(text)) >= 3
        and re.search(r"(?:共|总|合计).{0,8}(?:多少|几)[\u4e00-\u9fff]{0,4}[？?。]?$", text)
        is not None
    )
