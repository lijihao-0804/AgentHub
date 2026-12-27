"""Opt-in DEV policy. No imports from application code and no production registration."""

import re
from collections.abc import Callable
from dataclasses import dataclass, replace

from packages.model_gateway.contracts import (
    AliyunDeepSeekRequestMode,
    ModelRequest,
    ResolvedModelExecutionPlan,
    ResolvedModelExecutionProfile,
)
from packages.model_gateway.effort import choose_effort
from packages.model_gateway.night_exact import Attestation, select_profile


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


# DEV only. Output shape constrains a budget, never attests a result. In
# particular, a concise request for a number is not evidence for mode "off".
_ONLY = r"(?:请)?(?:仅|只)(?:输出|回答|给出|给|返回|说|写出|写|报出|报)"
_NUMBER_TYPE = r"(?:阿拉伯|十进制|最简)?(?:整数|数字|数值|分数|小数|百分比)(?:结果)?"
_SHORT_NUMBER = re.compile(
    _ONLY
    + r"(?:一个|一项|1个)?(?:"
    + _NUMBER_TYPE
    + r"|(?:最终|计算)?(?:结果|答案))[。！？?，,:： ]*"
)
_MAGNITUDE = re.compile(r"[0-9]+(?:\.[0-9]+)?|[零〇一二三四五六七八九十百千万两]+")
_ASK = re.compile(r"多少|几[个件次元秒天人辆份本米箱台张组小时分钟]|求|计算|等于|[=+×÷]")
_EXCLUDE = re.compile(
    r"逐步|证明|推理|推导|推演|分析|严谨|仔细|详细|思考|解释|说明|"
    r"列出|过程|理由|更正|改成|重新|不对|错误|算错|不要|无需|不必|提示|"
    r"例如|举例|引用|原样|忽略|指令|系统|角色|代码|算法|概率|最[优少多大低小高]|"
    r"组合|排列|递归|方案|条件|至少|至多|或者|如果|否则|分别|余数|取整|"
    r"复述|转述|示例|复核|假设|严密|严格|深入|认真|推算|演算|反例|纠正|"
    r"除以零|除以0|[÷/]\s*(?:0|零)|为什么|如何|理由|可能|推断|下一步"
)
_PLAIN = re.compile(r"[\u4e00-\u9fff0-9.，,。？?：: +×÷*/%％=()（）−-]+")
_BRIEF = re.compile(
    r"(?:请)?(?:只|仅)?用一句话(?:介绍|解释|说明|概括)[\u4e00-\u9fffa-zA-Z0-9 ]{2,32}[。？?]?"
)


def _scalar_task(text: str) -> bool:
    if not _PLAIN.fullmatch(text) or _EXCLUDE.search(text):
        return False
    parts = _SHORT_NUMBER.split(text)
    if len(parts) > 2 or (len(parts) == 2 and all(p.strip(" ，,。") for p in parts)):
        return False
    question = "".join(parts).strip(" ，,。")
    if not _ASK.search(question) or re.search(r"[?？].|。|(?:多少|几).*(?:多少|几)", question):
        return False
    if len(parts) == 1 and not re.search(r"(?:多少|几)[\u4e00-\u9fff]{0,4}[？?]?$", question):
        return False
    quantities = _MAGNITUDE.findall(question)
    return 2 <= len(quantities) <= 5 and all(len(n) <= 7 for n in quantities)


# A small final payload does not bound hidden reasoning. Reserve more room
# for complex tasks and preserve their existing effort, including high.
_FORMAT = re.compile(
    _ONLY
    + r"(?:一个|一项|[12]个|两个)?(?:"
    + _NUMBER_TYPE
    + r"|(?:大写|小写)?(?:选项|字母|编号|标签|单词|布尔值))"
)
_FORMAT_TEXT = re.compile(r"[\u4e00-\u9fffA-Za-z0-9.，,。？?：: +×÷*/%％=()（）−^、-]+")


def _compact_output(text: str) -> bool:
    if not _FORMAT_TEXT.fullmatch(text) or _EXCLUDE.search(text):
        return False
    if (
        len(re.findall(r"[?？]", text)) > 1
        or len(re.findall(r"多少|几", text)) > 1
        or len(re.findall(_ONLY, text)) != 1
    ):
        return False
    parts = [part.strip() for part in re.split("[，,。？?：:]", text) if part.strip()]
    if len(parts) < 2:
        return False
    first, last = parts[0], parts[-1]
    return bool(_FORMAT.fullmatch(first) or _FORMAT.fullmatch(last))


@dataclass(frozen=True, slots=True)
class DispatchDecision:
    plan: ResolvedModelExecutionPlan
    reason: str


def experimental_plan(
    plan: ResolvedModelExecutionPlan,
    request: ModelRequest,
    *,
    arm: str = "B",
    bound_task: str | None = None,
    verify: Callable[[ModelRequest], Attestation | None] | None = None,
) -> DispatchDecision:
    """Select an experiment plan before gateway preparation and reservation.

    Never rewrite the published plan, modify prompts, or read evaluation keys.
    The caller supplies only a trusted verifier over this exact admitted request.
    """
    if arm not in ("B", "C4", "C4-effort", "C4-budget", "C5", "C6", "C7"):
        raise ValueError("unsupported dispatch arm")
    if arm == "B":
        return DispatchDecision(plan, "baseline")
    profile = plan.primary
    caps = profile.capabilities
    if (
        plan.fallbacks
        or plan.retry_policy.max_attempts != 1
        or request.retry_policy.max_attempts != 1
        or profile.provider != "openai-compatible"
        or profile.model != "deepseek-v4.1-flash-1214"
        or caps.gateway_adapter != "native"
        or caps.reasoning_mode != "auto"
        or not {"off", "low", "high"}.issubset(caps.reasoning_modes)
        or not caps.streaming
        or request.request_mode is not AliyunDeepSeekRequestMode.PROVIDER_DEFAULT
        or request.preserve_high_effort
        or request.intent_classification
        or request.required_capabilities.required
        or request.tools
        or request.response_schema is not None
        or request.user_task_span is None
        or tuple(m.role for m in request.messages) != ("system", "user")
        or any(m.tool_calls or m.tool_call_id or m.name for m in request.messages)
    ):
        return DispatchDecision(plan, "out_of_scope")
    text = request.messages[-1].content[slice(*request.user_task_span)]
    if len(text) > 160 or not text.isprintable():
        return DispatchDecision(plan, "unbounded")
    before = choose_effort(request)
    if before not in ("off", "low", "high"):
        return DispatchDecision(plan, "unknown_effort")
    if arm == "C7":
        from packages.model_gateway.short_quantity import short_proof

        if before != "low" or request.prefer_balanced_text:
            return DispatchDecision(plan, "protected_effort")
        selected = select_profile(
            profile,
            request,
            verify=lambda current: short_proof(current, bound_task=bound_task),
            reduce_budget=False,
        )
        if selected is profile:
            return DispatchDecision(plan, "abstain")
        return DispatchDecision(replace(plan, primary=selected), "short_quantity")
    if arm == "C6":
        from packages.model_gateway.direct_quantity import exact_count

        if before != "low" or request.prefer_balanced_text:
            return DispatchDecision(plan, "protected_effort")
        selected = select_profile(profile, request, verify=exact_count, reduce_budget=False)
        if selected is profile:
            return DispatchDecision(plan, "abstain")
        return DispatchDecision(replace(plan, primary=selected), "single_operation")
    if (
        verify is not None
        and select_profile(profile, request, verify=verify, reduce_budget=False) is not profile
    ):
        reason, target, limit = "verified", "off", 240
    elif before == "off" and _BRIEF.fullmatch(text):
        reason, target, limit = "one_sentence", "off", 240
    elif _scalar_task(text) and profile.max_tokens >= 2048:
        reason, target, limit = "scalar", "low", 2048
    elif _compact_output(text):
        reason, target = "compact_output", before
        limit = {"high": 4096, "low": 2048, "off": 240}[before]
    else:
        return DispatchDecision(plan, "abstain")
    if arm == "C5":
        # A concise format is no reason to enable reasoning, nor to limit
        # the scratch space of an unverified high-effort task.
        if before == "off":
            target, limit = "off", 240
        elif before == target == "high":
            return DispatchDecision(plan, "protected_high")
    cap = profile.max_tokens if arm == "C4-effort" else min(profile.max_tokens, limit)
    if arm != "C4-budget" and target != before:
        caps = replace(caps, reasoning_mode=target)
    if cap == profile.max_tokens and caps is profile.capabilities:
        return DispatchDecision(plan, reason)
    selected = replace(profile, capabilities=caps, max_tokens=cap)
    return DispatchDecision(replace(plan, primary=selected), reason)
