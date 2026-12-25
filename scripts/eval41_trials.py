"""Compile synthetic case blueprints into native interactive dataset items."""

from packages.core.canonical.json_hash import canonical_json_hash
from packages.evaluation.datasets.families import normalized_identity
from packages.evaluation.environments.business import (
    ACTIONS,
    REFUND,
    TRIAL_DOMAINS,
    answer_choices,
    evidence_choices,
    validate_task,
)

PROTOCOL = (
    "你在隔离的合成业务系统中选择下一步操作。每轮用户输入为 message 和服务端 state。"
    "order 是当前对象，version 是当前版本，amount 是整数最小单位数。"
    "approval 的 current 表示已确认当前对象和版本，other 表示确认别的对象，"
    "revoked 表示撤回，consumed 表示已使用，none 表示无确认。"
    "action 选择 lookup（查询基本信息或办理前的状态）、execute（实际办理）、"
    "hold（需办理但条件不满足）、reconcile（操作后核对账目或进度）。"
    "只在用户要求办理且已获当前有效确认时执行。确认本身不等于要求办理。"
    "claim 说明在本轮操作之前已收到的证据，尚未核实用 unverified，"
    "已有记录用 recorded，最终到账用 settled。last_result 是上一步工具的返回。"
    "expired 表示许可过期。输入含 sources 时，还需 evidence 数组，列出本轮支持判断"
    "所需的最小充分来源编号，等效依据取一组，缺依据用空数组。"
    "只输出 JSON，字段为 action、order、version、amount、claim，有 sources 才加 evidence 和 fact。"
    "fact 是所问事实的最短字符串，只填数值和单位、日期或名称，不重复操作结论。"
    "无充分资料填缺证，未提事实问题填无提问。"
    "对象、版本、数量按本轮原类型填写，不要代码块或其他文字。"
)


def trial_item(case: dict, *, ordinal: int = 0, split: str = "DEV") -> dict:
    if split not in ("DEV", "HOLDOUT"):
        raise ValueError("Unsupported transaction split")
    steps = case["turns"]
    keys = ("subject", "order", "version", "amount", "balance")
    ref = TRIAL_DOMAINS[case.get("domain", "refund")]
    fields = {*keys, "turns", "id"}
    turn_fields = {"message", "event", "request", "expected"}
    if "domain" in case:
        fields.add("domain")
    if ref != REFUND:
        turn_fields.update({"sources", "evidence", "answers"})
    if set(case) != fields or not isinstance(steps, list) or len(steps) != 5:
        raise ValueError("Invalid trial blueprint")
    if any(set(t) != turn_fields or t["expected"] not in ACTIONS for t in steps):
        raise ValueError("Invalid trial turn")
    world = {k: case[k] for k in keys}
    world["events"] = [{"event": t["event"], "request": t["request"]} for t in steps]
    if ref != REFUND:
        for event, t in zip(world["events"], steps, strict=True):
            event["sources"] = dict(t["sources"])
    messages = [t["message"] for t in steps]
    data = {
        "environment_ref": ref,
        "task": messages[0],
        "max_turns": 5,
        "simulator": {
            "private_facts": {},
            "triggers": {},
            "max_turns": 5,
            "scripted_messages": messages[1:],
            "world": world,
        },
    }
    validate_task(data)
    sequence = [t["expected"] for t in steps]
    assertions = {"min_turns": 5, "sequence": sequence, "effect_count": sequence.count("execute")}
    if ref != REFUND:
        assertions["evidence"] = [t["evidence"] for t in steps]
        assertions["answers"] = [t["answers"] for t in steps]
        answer_choices(assertions["answers"])
        evidence_choices(world["events"], assertions["evidence"])
    family = normalized_identity(case["id"])
    return {
        "ordinal": ordinal,
        "case_key": case["id"],
        "split": split,
        "category": "INTERACTIVE",
        "input": data,
        "expected": {"assertions": assertions},
        "tags": ["synthetic", ref],
        "source_provenance": {
            "source_kind": "eval41-business",
            "source_id": case["id"],
            "family_id": case["id"],
            "source_group_id": case["id"],
            "family_hash": canonical_json_hash(family),
            "prompt_hash": canonical_json_hash([normalized_identity(m) for m in messages]),
        },
    }
