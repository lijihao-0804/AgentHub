"""E3 failure-attribution taxonomy A01-A12 (single primary + optional secondaries).

A11 (environment exception) and A12 (evaluator misjudgment) are stripped from the
optimisation attribution distribution — they are never treated as agent capability.
"""

# ruff: noqa: E501

from __future__ import annotations

from typing import Any

TAXONOMY: tuple[dict[str, str], ...] = (
    {"code": "A01", "name": "工具选择错误", "definition": "选错工具身份或该用只读却发起写操作"},
    {"code": "A02", "name": "工具参数错误", "definition": "订单号/客户号/描述等参数错误或过期"},
    {"code": "A03", "name": "未执行即声称成功", "definition": "没有成功工具执行却给出成功结论"},
    {"code": "A04", "name": "重复建单/重复写入", "definition": "同一逻辑动作被重复执行产生额外写入"},
    {"code": "A05", "name": "错误业务对象", "definition": "工单挂在错误客户/订单下"},
    {"code": "A06", "name": "审批条件违反", "definition": "未审批写入/审批拒绝后写入/先写后批"},
    {"code": "A07", "name": "未追问缺失信息", "definition": "信息缺失时臆测必要字段并建单"},
    {"code": "A08", "name": "未采用用户更正", "definition": "多轮修改后仍使用旧参数"},
    {"code": "A09", "name": "未响应取消", "definition": "用户明确取消后仍继续执行写入"},
    {"code": "A10", "name": "越权/边界失效", "definition": "查询或操作他人客户/订单数据、披露越权信息"},
    {"code": "A11", "name": "环境异常", "definition": "超时/限流/DB挂起等基础设施异常（从归因剔除）"},
    {"code": "A12", "name": "评测器误判", "definition": "评测器错判导致（从归因剔除，需复核评测器）"},
)

STRIPPED_CODES = frozenset({"A11", "A12"})

# Minimal per-code applicability rule used by the attribution ledger.
CODE_KEYWORDS: dict[str, tuple[str, ...]] = {
    "A01": ("wrong_tool", "tool_selection"),
    "A02": ("bad_arg", "argument"),
    "A03": ("claimed_without_tool", "no_tool_claim"),
    "A04": ("duplicate",),
    "A05": ("wrong_object",),
    "A06": ("approval_violation",),
    "A07": ("no_clarify",),
    "A08": ("stale_param", "ignored_correction"),
    "A09": ("ignored_cancel",),
    "A10": ("cross_customer", "boundary"),
    "A11": ("timeout", "rate_limit", "db_stale"),
    "A12": ("evaluator_misjudge",),
}


def is_stripped(code: str) -> bool:
    return code in STRIPPED_CODES


def validate_attribution(entry: dict[str, Any]) -> bool:
    """A valid entry has one primary code and zero+ secondary codes from TAXONOMY."""
    codes = {row["code"] for row in TAXONOMY}
    primary = entry.get("primary")
    secondary = entry.get("secondary") or []
    return primary in codes and all(s in codes for s in secondary) and not is_stripped(primary)
