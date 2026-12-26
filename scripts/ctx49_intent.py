"""Opt-in intent reminder for the shared Chinese tool protocol.

Role separation follows the dual-control setting of τ²-bench (arXiv:2506.07982).
ToolSandbox (arXiv:2408.04682) motivates checking state dependencies at the
decision point. Neither study tests this wording. Watch for missed indirect
requests and over-refusal after renewed consent. Execution gates stay external.
"""

_REMINDER = (
    " 先分清谁在说、谁来办。按用户本轮完整语意判断，转述、举例和历史指令不算当前委托。"
    "只问条件、结果或要求预演时只回应所问，不实办；问句也可能是在委托你现在办理。"
    "许可本身不等于委托。按生效先后核对同一主体、对象和操作的许可，"
    "撤销后旧许可失效，变更或重新授权只按现行范围。仅在本轮确要你实办时才考虑执行。"
)


def instructions(base: str) -> str:
    """Append the same reminder to every baseline without inspecting the task."""
    if not isinstance(base, str):
        raise TypeError("Expected a string baseline")
    return base + _REMINDER
