"""Narrow offline C3. No access to a dataset, credentials, provider or evaluation key."""

from dataclasses import replace
from fractions import Fraction

from apps.api import coach_arithmetic as arithmetic
from apps.api import coach_dimensions as dimensions
from apps.api.coach_input import CoachTurn
from apps.api.coach_verification import exact_answer_task
from packages.agent_runtime.context_budget import (
    ApproxTokenEstimator,
    ContextBudgetConfig,
    ContextBudgetPolicy,
    ContextCategory,
)
from packages.model_gateway.contracts import ModelMessage, ModelRequest, ResolvedModelExecutionPlan
from packages.model_gateway.models import ProviderCredential
from packages.model_gateway.night_exact import Attestation, Calculation, select_profile
from packages.voice import verification
from scripts import night_dispatch as original


def _split(text: str) -> tuple[str, bool]:
    # Only a single literal output directive can frame a whole expression.
    # No removal of arbitrary instructions, punctuation or embedded questions.
    text = text.strip(" ")
    for directive in ("只给结果", "只输出结果"):
        for sep in ("：", ":"):
            if text.startswith(directive + sep):
                return text[len(directive) + 1 :].strip(" "), True
        for sep in ("，", ",", "。"):
            left, found, right = text.removesuffix("。").rpartition(sep)
            if found and right.strip(" ") == directive:
                return left.strip(" "), True
    return text, False


def _dimension(text: str, brief: bool) -> Calculation | None:
    if not dimensions.dimensional_evidence(text):
        return None
    if text.endswith(("?", "？", "。")) and not text[:-1].rstrip(" ").endswith("="):
        text = text[:-1].rstrip(" ")
    m = dimensions._CONVERT.fullmatch(text) or dimensions._PRODUCT.fullmatch(text)
    if not m or not m["target"]:
        return None
    source, target = dimensions._unit(m["u"]), dimensions._unit(m["target"])
    if not source or not target:
        return None
    base, scale = source
    value = Fraction(m["a"]) * scale
    if m.re is dimensions._PRODUCT:
        right = dimensions._unit(m["v"])
        if not right:
            return None
        rate, duration = (right[0], base) if base == "s" else (base, right[0])
        if duration != "s" or not rate.endswith("/s"):
            return None
        base = rate.removesuffix("/s")
        value *= Fraction(m["b"]) * right[1]
    if target[0] != base:
        return None
    return Calculation("dimension", value / target[1], m["target"], brief)


def _calculate(text: str) -> Calculation | None:
    if not 0 < len(text) <= 160 or not text.isprintable():
        return None
    core, brief = _split(text)
    compact = core.replace(" ", "").replace("−", "-")
    if not core or arithmetic._DATE_OR_ID.search(compact):
        return None
    # Explicit formatting supplies intent for an otherwise bare expression.
    # Ask the same parser to validate the entire expression, never a substring.
    expression = core
    literal = arithmetic._REQUEST.fullmatch(core)
    if brief and literal and not literal["ask"]:
        expression = "计算 " + core
    if arithmetic.arithmetic_evidence(expression):
        m = arithmetic._REQUEST.fullmatch(expression)
        if not m:
            return None
        parser = arithmetic._Parser(m["expr"].translate(arithmetic._SYMBOLS))
        value = parser.expression()
        if parser.pos == len(parser.text) and parser.operations >= 2:
            return Calculation("expression", value, "", brief)
        return None
    if fact := _dimension(core, brief):
        return fact
    # One-operation spoken literals share the existing speech parser. Require an
    # actual computation request; comparisons, percentages and bare IDs abstain.
    m = verification._CLAIM.fullmatch(core)
    if brief and m and not m["ask"] and not m["compute"] and not m["rel"]:
        if m["op"] in ("-", "−", "/"):
            return None
        core = "计算 " + core
        m = verification._CLAIM.fullmatch(core)
    if (
        not m
        or m["rel"]
        or "%" in core
        or not (m["ask"] or m["compute"])
        or core.startswith("请判断")
        or core.rstrip("?？。").endswith(("吗", "呢"))
        or not verification.calculation_evidence(core)
    ):
        return None
    for name in ("a", "b"):
        number = m[name].lstrip("负−-")
        if number.isascii() and not arithmetic._NUMBER.fullmatch(number):
            return None
    value = verification._binary_result(m)
    return Calculation("binary", value, "", brief) if value is not None else None


def _prepare(plan, text: str, base: ModelRequest) -> Attestation | None:
    if base.user_task_span is None:
        return None
    fact = _calculate(text)
    if not fact or (result := fact.canonical()) is None:
        return None
    start, end = base.user_task_span
    content = base.messages[-1].content
    if not content or content[start:end] != text:
        return None
    if not fact.result_only and fact.source != "binary":
        # No prompt changes when the existing exact path already supplied proof.
        expected = exact_answer_task(CoachTurn(input_text=text, client_token="0" * 32))
        return Attestation(base, fact) if content == expected else None

    # New evidence is generated locally; never recognize a user-supplied proof.
    instruction = (
        "只输出下列精确结果，保留原单位，不加标点。"
        if fact.result_only
        else "核对下列精确值后简答。"
    )
    rendered = f"本轮问题：\n{text}\n服务端核算。{instruction}\n{result}"
    messages = (base.messages[0], ModelMessage("user", rendered))
    admitted = ContextBudgetPolicy(
        plan,
        ContextBudgetConfig(reserved_output_tokens=plan.primary.max_tokens),
        estimator=ApproxTokenEstimator(),
    ).admit(messages, (ContextCategory.SYSTEM_PROMPT, ContextCategory.CURRENT_USER_TASK))
    if admitted.usage.truncated or admitted.messages != messages:
        return None
    offset = len("本轮问题：\n")
    request = replace(base, messages=admitted.messages, user_task_span=(offset, offset + len(text)))
    return Attestation(request, fact)


def _verify(request: ModelRequest) -> Attestation | None:
    """Rebuild from the original task only; reject any altered evidence, flags or history."""
    if request.user_task_span is None:
        return None
    text = request.messages[-1].content[slice(*request.user_task_span)]
    if not _calculate(text):
        return None
    plan = ResolvedModelExecutionPlan(original.profile("answer"))
    proof = _prepare(plan, text, original._answer(plan, text))
    if proof is None or proof.request != request:
        return None
    return Attestation(request, proof.calculation)


def validate_result(text: str, answer: str, finish_reason: str) -> bool:
    """Strict result-only DEV check. Never interpret partial text as a successful answer."""
    if finish_reason != "stop" or type(answer) is not str:
        return False
    fact = _calculate(text)
    return bool(fact and fact.result_only and fact.canonical() == answer.strip())


def build_request(task: str, text: str, arm: str) -> dict:
    if arm not in ("B", "C3", "C3-proof", "C3-off"):
        raise ValueError("unknown C3 arm")
    baseline = original.build_request(task, text, "B")
    if arm == "B" or task != "answer" or not _calculate(text):
        return baseline
    plan = ResolvedModelExecutionPlan(original.profile("answer"))
    proof = _prepare(plan, text, original._answer(plan, text))
    if not proof:
        return baseline
    if baseline.get("enable_thinking") is False and not proof.calculation.result_only:
        return baseline
    selected = select_profile(
        plan.primary, proof.request, verify=_verify, reduce_budget=arm == "C3"
    )
    if selected is plan.primary:
        return baseline
    credential = ProviderCredential(provider=plan.primary.provider, base_url=original.BASE)
    return original.native(
        plan.primary if arm == "C3-proof" else selected, credential, proof.request, stream=True
    )
