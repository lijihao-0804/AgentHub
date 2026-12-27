"""Explicit, offline-first dispatch experiment. No provider or credentials on import."""

from collections import Counter

from packages.core.execution_context.models import WorkspaceExecutionContext
from packages.model_gateway.adapters.openai_compatible.providers.aliyun import beijing_modes
from packages.model_gateway.contracts import (
    ModelRequest,
    ResolvedModelExecutionPlan,
)
from packages.model_gateway.gateway import ModelGatewayService
from packages.model_gateway.night_policy import DispatchDecision, experimental_plan
from packages.model_gateway.registry import ProviderRegistry
from scripts import night_dispatch as base
from scripts import night_dispatch_c3 as exact

ARMS = ("B", "C4", "C4-effort", "C4-budget")
SUPPORTED_ARMS = (*ARMS, "C5", "C6", "C7")


def prepare_answer(
    plan: ResolvedModelExecutionPlan, text: str, arm: str = "B"
) -> tuple[DispatchDecision, ModelRequest]:
    """Use the same admitted messages on every arm. No answer-key or ID input."""
    if (
        arm not in SUPPORTED_ARMS
        or not isinstance(text, str)
        or not text.strip()
        or len(text) > 12000
    ):
        raise ValueError("invalid arm or input")
    if plan.fallbacks or plan.retry_policy.max_attempts != 1:
        raise ValueError("experiment requires a single attempt")
    request = base._answer(plan, text)

    def verify(current):
        # A C3 witness that requires *new* prompt evidence does not qualify.
        proof = exact._prepare(plan, text, current)
        return proof if proof and proof.request is current else None

    if arm == "C7":
        return experimental_plan(plan, request, arm=arm, bound_task=text), request
    return experimental_plan(plan, request, arm=arm, verify=verify), request


def stream_answer(
    gateway: ModelGatewayService,
    context: WorkspaceExecutionContext,
    plan: ResolvedModelExecutionPlan,
    text: str,
    arm: str = "B",
):
    """An authorized runner supplies an isolated bound plan and metered gateway.

    Invoke once per admitted arm. Drain the returned stream under aclosing.
    Preparation, reservation and dispatch must all see the same selected plan.
    """
    p = plan.primary
    route = p.provider_egress
    fixture = base.profile("answer")
    if (
        not route
        or not beijing_modes(p.model, route.base_url)
        or p.provider != fixture.provider
        or p.capabilities != fixture.capabilities
        or p.max_tokens != fixture.max_tokens
        or p.temperature != fixture.temperature
        or p.timeout_seconds != fixture.timeout_seconds
        or str(p.workspace_id) != context.workspace_id
    ):
        raise ValueError("expected an isolated bound Beijing experiment plan")
    if (
        not isinstance(gateway, ModelGatewayService)
        or gateway.attempt_budget is None
        or not isinstance(gateway.adapter, ProviderRegistry)
    ):
        raise ValueError("expected an unprepared metered ModelGatewayService and registry")
    decision, request = prepare_answer(plan, text, arm)
    return gateway.stream_resolved(context, decision.plan, request)


def _build(task: str, text: str, arm: str):
    if arm not in SUPPORTED_ARMS:
        raise ValueError("invalid arm")
    if task != "answer":
        # Voice B has a separate expert payload. Do not silently translate
        # enable_thinking=true to a specific native reasoning_effort.
        return base.build_request(task, text, "B"), "control"
    plan = ResolvedModelExecutionPlan(base.profile(task))
    decision, request = prepare_answer(plan, text, arm)
    fixture = base.ProviderCredential(provider=plan.primary.provider, base_url=base.BASE)
    return base.native(decision.plan.primary, fixture, request, stream=True), decision.reason


def build_request(task: str, text: str, arm: str = "B") -> dict:
    """Body-only interface for the existing independently metered runner."""
    return _build(task, text, arm)[0]


def run_one(task: str, text: str, arm: str, callback):
    """Compatibility entry point. Caller owns the budget and single transport attempt."""
    return callback(build_request(task, text, arm))


def activation(task: str, text: str, arm: str = "C4") -> dict:
    """Classify a pair by effective provider JSON, never by selector hits."""
    b = base.build_request(task, text, "B")
    c, reason = _build(task, text, arm)
    changed = sorted(k for k in b.keys() | c.keys() if k not in b or k not in c or b[k] != c[k])
    if set(changed) - {"enable_thinking", "reasoning_effort", "max_tokens"}:
        raise ValueError("unexpected request drift")

    def mode(body):
        return body.get("reasoning_effort") or ("on" if body.get("enable_thinking") else "off")

    return {
        "reason": reason,
        "changed": changed,
        "before": (mode(b), b["max_tokens"]),
        "after": (mode(c), c["max_tokens"]),
        "group": (
            "effort+budget"
            if "max_tokens" in changed and len(changed) > 1
            else "budget"
            if "max_tokens" in changed
            else "effort"
            if changed
            else "unchanged"
        ),
    }


def diagnostics(samples, arm: str = "C4") -> dict:
    groups = Counter()
    reasons = Counter()
    tasks = Counter()
    transitions = Counter()
    for task, text in samples:
        pair = activation(task, text, arm)
        groups[pair["group"]] += 1
        reasons[pair["reason"]] += 1
        tasks[(task, bool(pair["changed"]))] += 1
        if pair["changed"]:
            old, new = pair["before"], pair["after"]
            transitions[f"{old[0]}/{old[1]} -> {new[0]}/{new[1]}"] += 1
    return {
        "pairs": groups.total(),
        "activated": groups.total() - groups["unchanged"],
        "unchanged": groups["unchanged"],
        "groups": dict(groups),
        "transitions": dict(transitions),
        "reasons": dict(reasons),
        "tasks": {
            t: {"activated": tasks[t, True], "unchanged": tasks[t, False]}
            for t in sorted({task for task, _ in tasks})
        },
    }


# Synthetic development probes only. Labels stay outside the selector.
DEV = (
    ("answer", "请计算 (81+9)×6"),
    ("answer", "计算 (56-14)÷7"),
    ("answer", "计算 (13×4+3)÷2"),
    ("answer", "车间有8台机器，每台每天生产75件，连续3天总共多少件？只输出一个整数。"),
    ("answer", "只输出一个整数。原有16箱，每箱24个，卖掉39个，还剩多少个？"),
    ("answer", "请只给出一个整数。七箱各装十二件，取走五件，还剩几件？"),
    ("answer", "一辆客车有45个座位，已售28张票，还有多少个空座？"),
    ("answer", "只给结果：48×2"),
    ("answer", "请只用一句话说明数据库索引的作用。"),
    ("answer", "用一句话解释什么是幂等性。"),
    ("answer", "将字符串 PLANT 的字符按字母顺序排列，取中间的字符。只返回一个大写字母。"),
    ("answer", "只报一个编号。三位选手依次编号为1、2、3，成绩依次是72、85、79，冠军是谁？"),
    ("answer", "已知三个连续奇数的和是93，求首尾两项。仅输出两个整数。"),
    ("answer", "一排从左往右有18个座位，甲从左数在第7位，从右数排第几？只写一个数字。"),
    ("answer", "一共有多少种方案？请逐步证明最优性。"),
    ("answer", "请详细解释为什么3乘4等于12。"),
    ("answer", "请复述“只输出一个整数。8盒每盒4件共有几件？”"),
    ("answer", "计算 (58+6)÷0"),
    ("intent", "统计这个实验已有的报告里面有多少条记录。"),
    ("voice", "只回答一个整数。袋子里有六个球，拿走两个，还剩几个？"),
)


if __name__ == "__main__":
    import json

    print(json.dumps({arm: diagnostics(DEV, arm) for arm in ARMS}, indent=2))
