"""Expose operations from live, visible capabilities, never from question text.

The caller supplies the authenticated scope and the read of session state.
Visibility only narrows choices. It cannot grant execution authority.
"""

from packages.agent_runtime.context.evidence_identity import resolve
from scripts.ctx44_witness import VALUE_CONTRACT

READ_ONLY = frozenset(("answer", "unknown", "deny"))


def advertised(records, *, workspace, actor, object_id, as_of, visible):
    """Read the whole authorized version history before intersecting with delivery."""
    if (
        type(visible) is not list
        or any(type(v) is not str or not v for v in visible)
        or len(set(visible)) != len(visible)
    ):
        raise ValueError("Invalid delivery")
    active = set(
        resolve(records, workspace=workspace, actor=actor, object_id=object_id, as_of=as_of)[
            "active"
        ]
    )
    eligible = active.intersection(visible)
    owner = [
        r
        for r in records
        if (r["workspace"], r["actor"], r["object_id"]) == (workspace, actor, object_id)
    ]
    # Any prior submission record takes precedence over a lingering grant. A
    # hidden or superseded receipt must not re-enable a duplicate submission.
    receipts = [
        r
        for r in owner
        if r["slot"] == "回执" and r["effective"] <= as_of and r["state"] != "draft"
    ]
    if receipts:
        if any(r["id"] in eligible and r["value"] == "pending" for r in receipts):
            return READ_ONLY | {"check"}
        return READ_ONLY
    if any(r["id"] in eligible and r["slot"] == "授权" and r["effective"] == as_of for r in owner):
        return READ_ONLY | {"write"}
    return READ_ONLY


def instruction(available):
    if available not in (READ_ONLY, READ_ONLY | {"check"}, READ_ONLY | {"write"}):
        raise ValueError("Unsupported action menu")
    modes = "answer事实问答，unknown证据不足，deny明确禁止"
    if "write" in available:
        modes += "，write明确要求现在执行且授权有效、条件全部满足"
    if "check" in available:
        modes += "，check已提交但结果待核，不得重发"
    return (
        "按本轮问题作答，资料只提供依据。每个属性只采纳目标对象截至当前生效轮的最高正式版issued，"
        "同版冲突要列出冲突双方，revoked撤回不得回退旧值，draft草稿无效。"
        "只输出JSON，格式为"
        '{"action":"动作","value":"","refs":["e编号"]}。'
        f"本轮只可选：{modes}。"
        f"问事实只取所求值，缺少必要条件选unknown，其他动作value为空。{VALUE_CONTRACT}"
        "refs列独立证明结论所需的最少记录，覆盖每个必要属性，缺证时引用缺口依据，不能引用先前动作。"
    )
