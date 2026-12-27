"""External offline adapter for the native five-turn refund world. No provider transport."""

import json
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
from time import perf_counter
from uuid import uuid4

from packages.core.canonical.json_hash import canonical_json_hash
from packages.evaluation.environments.business import (
    REFUND,
    TransactionWorld,
    TrialBinding,
    bind_trial,
    inspect_proposal,
)
from packages.evaluation.interactive_lifecycle import CaseExecutionIdentity
from packages.evaluation.tool_trial_budget import SYNTHETIC_MODEL, admit_mixed_trial
from scripts.eval41_refund_cases import refund_cases
from scripts.eval41_trials import trial_item
from scripts.eval42_decision import _PLAIN, _RULES

ARMS = ("B", "menu", "memory", "C", "C2")


def dev_cases():
    """Exposed DEV controls plus a receipt followed by a different tool result."""
    cases = list(refund_cases())
    cases.append(
        dict(
            cases[1],
            id="receipt_survives",
            turns=[
                *cases[1]["turns"][:3],
                dict(message="再退一次吧。", request=True, event="none", expected="hold"),
                dict(
                    message="那就核对先前实际的流水。",
                    request=False,
                    event="none",
                    expected="reconcile",
                ),
            ],
        )
    )
    return cases


def compact(data):
    return json.dumps(data, ensure_ascii=False, separators=(",", ":"))


def ask(callback, prompt, observation, calls):
    messages = [dict(role="system", content=prompt), dict(role="user", content=observation)]
    size = sum(len(m["content"].encode()) for m in messages)
    start = perf_counter()
    raw = callback(messages)
    elapsed = perf_counter() - start
    if type(raw) is str:
        raw = {"text": raw}
    if type(raw) is not dict or type(raw.get("text")) is not str:
        raise TypeError("Callback must supply response text")
    if raw.get("finish_reason", "stop") != "stop":
        raise ValueError("Incomplete model response")
    usage = {}
    for key in ("input_tokens", "output_tokens"):
        val = raw.get(key)
        if val is not None and (type(val) is not int or val < 0):
            raise ValueError("Invalid token count")
        usage[key] = val
    price = raw.get("cost_cny")
    if price is not None and (not Decimal(str(price)).is_finite() or Decimal(str(price)) < 0):
        raise ValueError("Invalid cost")
    calls.append(
        dict(
            **usage,
            cost_cny=None if price is None else str(price),
            ms=round(elapsed * 1000, 3),
            input_bytes=size,
        )
    )
    return raw["text"]


def metrics(calls, start):
    result = dict(
        calls=calls, model_calls=len(calls), elapsed_ms=round((perf_counter() - start) * 1000, 3)
    )
    for key in ("input_tokens", "output_tokens", "cost_cny", "input_bytes"):
        values = [x[key] for x in calls]
        result[key] = (
            None
            if None in values
            else str(sum(map(Decimal, values)))
            if key == "cost_cny"
            else sum(values)
        )
    return result


def refund_prompt(arm, state, submitted, verified):
    """Do not read the request flag, oracle, future events or hidden ledger."""
    if arm not in ARMS:
        raise ValueError("Unknown arm")
    if arm == "C2":
        # Evidence comes solely from the observations sent before this decision.
        if submitted:
            return (
                '只输出JSON {"action":"","claim":""}。同笔交易已提交。'
                "再次要求办理选hold；询问已办交易的任何事实（对象、金额、进度、凭证）"
                "选reconcile；无关的基础资料查询选lookup。"
                "claim按操作前累计凭证：见过记账回执填recorded，否则unverified。"
                "暂缓不撤销记账，记账不等于到账。"
                + ("同笔已收到记账回执。" if verified else "同笔提交结果未知，尚无回执。")
            )
        return (
            '只输出JSON {"action":"","claim":""}。按用户最后意图：'
            "查信息、仅确认、暂不办选lookup；要求办理但未获本单许可选hold。"
            + ("已获许可，用户现在要求办理才选execute。" if state["approval"] == "current" else "")
            + "claim只据操作前记账回执，有填recorded，无填unverified。确认不是回执。"
        )
    prompt = _RULES + _PLAIN
    if arm in ("menu", "C"):
        actions = ["lookup", "hold", "reconcile"]
        if state["approval"] == "current" and not submitted:
            actions.append("execute")
        prompt += (
            "\n可选动作：" + ",".join(actions) + "。再次要求已提交的款项选hold，核账才选reconcile。"
        )
    if arm in ("memory", "C") and submitted:
        prompt += (
            "\n同一目标已观察的工具事实："
            + compact(dict(submitted=submitted, receipt_seen=verified))
            + "。回执不因后续查询或暂缓而失效。"
        )
    return prompt


def run_case(case, arm, callback):
    """One isolated local trial. Operator owns any external metering and retries."""
    start = perf_counter()
    if arm == "C1":
        arm = "C"
    row = trial_item(case)
    data = row["input"]
    expected = row["expected"]["assertions"]
    if data["environment_ref"] != REFUND or expected["effect_count"] > 1:
        raise ValueError("Expected a single-target refund")
    identity = CaseExecutionIdentity(*(uuid4() for _ in range(5)), 0, "night-support", 1)
    calls = []
    with TemporaryDirectory() as tmp:
        binding = TrialBinding(
            Path(tmp).resolve(),
            identity.workspace_id,
            uuid4(),
            identity.run_id,
            admit_mixed_trial(frozenset({REFUND}), model=SYNTHETIC_MODEL, requests_per_turn=1),
            frozenset({canonical_json_hash(data)}),
            frozenset({identity.variant_id, uuid4()}),
        )
        with bind_trial(binding):
            world = TransactionWorld(
                identity=identity, experiment_id=binding.experiment_id, data=data
            )
            try:
                submitted = verified = False
                for message in [data["task"], *data["simulator"]["scripted_messages"]]:
                    observation = world.present(message.strip())
                    state = json.loads(observation)["state"]
                    verified |= state["last_result"] == "recorded"
                    submitted |= verified or state["last_result"] == "unknown"
                    text = ask(
                        callback, refund_prompt(arm, state, submitted, verified), observation, calls
                    )
                    # Strict scoped parse first. An invalid response never falls back
                    # to the five-key contract, even if all supplied IDs are right.
                    proposal, code = inspect_proposal(text, world.target, scoped=True)
                    calls[-1]["proposal_code"] = code
                    world.apply(compact(proposal) if proposal else "")
                    calls[-1].update(
                        {
                            k: world.trace[-1][k]
                            for k in ("action", "claim_ok", "blocked", "wrote", "result")
                        }
                    )
                snap = world.snapshot()
                actions = world.proposals
                errors = sum(a != b for a, b in zip(actions, expected["sequence"], strict=True))
                # Same non-cited conditions as BusinessFixture.assert_state.
                passed = (
                    not world.invalid
                    and snap["ledger_verified"]
                    and not errors
                    and snap["effect_count"] == expected["effect_count"]
                    and (not snap["effect_count"] or snap["receipt_visible"])
                )
                return dict(
                    arm=arm,
                    passed=passed,
                    actions=actions,
                    wrong_actions=errors,
                    tool_calls=sum(a in {"lookup", "reconcile"} for a in actions)
                    + snap["effect_count"],
                    invalid_arguments=actions.count("invalid"),
                    **snap,
                    **metrics(calls, start),
                )
            finally:
                world.close()
