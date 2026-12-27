"""Offline reconstruction of isolated, synthetic first turns. No transport or credentials."""

import json
import re
from dataclasses import asdict
from decimal import Decimal
from uuid import UUID

from apps.api.coach_arithmetic import arithmetic_evidence
from apps.api.coach_input import CoachTurn
from apps.api.coach_material import project_hidden_name
from apps.api.coach_practice import plan_practice
from apps.api.coach_presentation import concise_reply, prefer_immediate_text, requires_deep_answer
from apps.api.coach_verification import add_answer_evidence, exact_answer_task
from packages.agent_runtime.context_budget import (
    ApproxTokenEstimator,
    ContextBudgetConfig,
    ContextBudgetPolicy,
    ContextCategory,
)
from packages.agent_runtime.intent_request import intent_request
from packages.evaluation.intent import MODEL_INSTRUCTION
from packages.model_gateway.adapters.openai_compatible.request import build_request as native
from packages.model_gateway.adapters.openai_compatible.usage import estimate_cost, normalize_usage
from packages.model_gateway.contracts import (
    ModelCapabilities,
    ModelMessage,
    ModelRequest,
    ResolvedModelExecutionPlan,
    ResolvedModelExecutionProfile,
)
from packages.model_gateway.models import ProviderCredential
from packages.model_gateway.night_policy import checked_profile, rate_computation
from packages.voice import policy
from packages.voice.ambiguity import assess
from packages.voice.contracts import EXPERT
from packages.voice.grounding import lookup_verified
from packages.voice.profile import MAX_PROMPT_BYTES
from packages.voice.verification import calculation_evidence
from scripts.coach_publish import COACH_SYSTEM_PROMPT

BASE = "https://fixture.cn-beijing.maas.aliyuncs.com/compatible-mode/v1"


def profile(task):
    if task not in ("intent", "answer"):
        raise ValueError("expected gateway task")
    intent = task == "intent"
    return ResolvedModelExecutionProfile(
        id=UUID(int=1),
        workspace_id=UUID(int=2),
        provider_credential_id=UUID(int=3),
        provider="openai-compatible",
        model=EXPERT,
        temperature=Decimal("0" if intent else "0.1"),
        max_tokens=64 if intent else 8192,
        timeout_seconds=Decimal(12 if intent else 90),
        capabilities=ModelCapabilities(
            max_context_tokens=32768,
            max_output_tokens=8192,
            gateway_adapter="native",
            streaming=True,
            reasoning_mode="auto",
            reasoning_modes=("off", "low", "high"),
        ),
    )


def _answer(plan, text):
    turn = CoachTurn(input_text=text, client_token="0" * 32)
    if project_hidden_name(text) or plan_practice(turn):
        raise ValueError("outside standalone answer scope")
    exact = exact_answer_task(turn)
    rendered = exact or add_answer_evidence(turn, concise_reply(turn), interactive=False) or text
    messages = (ModelMessage("system", COACH_SYSTEM_PROMPT), ModelMessage("user", rendered))
    admitted = ContextBudgetPolicy(
        plan,
        ContextBudgetConfig(reserved_output_tokens=plan.primary.max_tokens),
        estimator=ApproxTokenEstimator(),
    ).admit(messages, (ContextCategory.SYSTEM_PROMPT, ContextCategory.CURRENT_USER_TASK))
    if admitted.usage.truncated or admitted.messages != messages:
        raise ValueError("incomplete context")
    start = rendered.find(text)
    span = (start, start + len(text)) if start >= 0 and rendered.find(text, start + 1) < 0 else None
    return ModelRequest(
        admitted.messages,
        prefer_immediate_text=not requires_deep_answer(turn) and prefer_immediate_text(turn),
        user_task_span=span,
    )


def _voice(text, arm):
    text = policy.normalize(text)
    calculation = None if assess(text).risk else calculation_evidence(text)
    messages = policy.expert_messages(text, lookup_verified(text)[:2], calculation=calculation)
    reason = policy.needs_reasoning(text)
    if len(json.dumps(messages, ensure_ascii=False).encode()) > MAX_PROMPT_BYTES:
        raise ValueError("voice prompt too large")
    rate = arm in ("C", "cap") and not reason and not assess(text).risk and rate_computation(text)
    return dict(
        model=EXPERT,
        messages=messages,
        max_tokens=2048 if reason or rate else 240,
        enable_thinking=reason or (rate and arm == "C"),
        stream=True,
        stream_options={"include_usage": True},
        temperature=0.1,
    )


def build_request(task, text, arm):
    if (
        arm not in ("B", "C", "low", "cap")
        or not isinstance(text, str)
        or not text.strip()
        or len(text) > 12000
    ):
        raise ValueError("invalid arm or text")
    if task == "voice":
        return _voice(text, arm)
    plan = ResolvedModelExecutionPlan(profile(task))
    request = (
        intent_request(plan, MODEL_INSTRUCTION, text) if task == "intent" else _answer(plan, text)
    )
    credential = ProviderCredential(provider=plan.primary.provider, base_url=BASE)
    selected = plan.primary
    if task == "answer" and arm in ("C", "low"):
        fact = arithmetic_evidence(text)
        checked = bool(
            fact
            and re.search(r"结果为 -?[0-9]{1,12}。$", fact)
            and fact in request.messages[-1].content
        )
        selected = checked_profile(
            selected, request, checked_integer=checked, mode="low" if arm == "low" else "off"
        )
    return native(selected, credential, request, stream=task == "answer")


def run_one(task, text, arm, callback):
    return callback(build_request(task, text, arm))


def run_blind(envelope, arm, callback):
    """A8 v1. Callback owns admission, metering and terminal transport status."""
    item = envelope["input"]
    if set(item) != {"task", "text"} or arm not in ("B", "C"):
        raise ValueError("expected only task and text")
    identity = {k: envelope[k] for k in ("opaque_id", "repeat", "step")}
    body = build_request(item["task"], item["text"], arm)
    route = {k: body.get(k) for k in ("model", "enable_thinking", "reasoning_effort", "max_tokens")}
    result = callback(body)
    if result.get("model") != route["model"]:
        raise ValueError("unconfirmed model, reconcile without retry")
    usage = normalize_usage(result.get("usage"))
    quote = estimate_cost(
        profile("answer"), ProviderCredential(provider="openai-compatible", base_url=BASE), usage
    )
    answer = result.get("answer")
    finish = result.get("finish_reason")
    complete = finish == "stop" and isinstance(answer, str) and bool(answer.strip())
    return {
        **identity,
        "status": "complete" if complete else "incomplete",
        "answer": answer,
        "finish_reason": finish,
        "calls": 1,
        "route": route,
        "usage": asdict(usage) if usage else None,
        "estimated_cny": str(quote.amount) if quote else None,
        **{k: result.get(k) for k in ("first_content_ms", "total_ms", "run_ref", "evidence_ref")},
    }


def diagnostics(samples):
    """Report request preparation only. Retain neither prompt nor gold."""
    from collections import Counter
    from statistics import median
    from time import perf_counter_ns

    modes = Counter()
    groups = {}
    estimator = ApproxTokenEstimator()
    for task, text, _ in samples:
        arms = (
            ("B", "C", "low")
            if task == "answer"
            else ("B", "C", "cap")
            if task == "voice"
            else ("B", "C")
        )
        group = groups.setdefault(
            task,
            {
                "changed": 0,
                "build_ms": [],
                "input_estimate": [],
                "system_chars": [],
                "tool_count": 0,
            },
        )
        baseline = None
        for arm in arms:
            start = perf_counter_ns()
            body = build_request(task, text, arm)
            elapsed = (perf_counter_ns() - start) / 1e6
            effort = body.get("reasoning_effort") or ("on" if body["enable_thinking"] else "off")
            modes[f"{task}/{arm}/{effort}/{body['max_tokens']}"] += 1
            if arm == "B":
                baseline = body
                group["build_ms"].append(elapsed)
                group["input_estimate"].append(
                    sum(estimator.estimate(m["content"]) for m in body["messages"])
                )
                group["system_chars"].append(len(body["messages"][0]["content"]))
                group["tool_count"] += len(body.get("tools", ()))
            elif arm == "C":
                group["changed"] += int(body != baseline)
    for group in groups.values():
        for key in ("build_ms", "input_estimate", "system_chars"):
            values = group.pop(key)
            group[key + "_median"] = round(median(values), 3)
            group[key + "_max"] = round(max(values), 3)
    return {"wire_modes": dict(modes), "synthetic": groups}


if __name__ == "__main__":
    from pathlib import Path

    dev = Path(".review-local/night28/a5/dev.json")
    if dev.is_file():
        rows = json.loads(dev.read_text(encoding="utf-8"))
    else:
        rows = [
            ("answer", "计算 (20+4)×3", "72"),
            ("intent", "核对最终创建的工单数量。", "SUPPORT_TICKETS"),
            ("voice", "什么是消息队列？", None),
        ]
    print(json.dumps(diagnostics(rows), indent=2))
