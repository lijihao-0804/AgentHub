"""Legacy Coach prompt boundaries for the local effort classifier only.

Explicit user_task_span is authoritative. Never use this compatibility parser
to replace text on the wire or to infer permissions.
"""

import re

# Inspect only bounded text. Coach wraps the learner's question before appending
# presentation rules, references and untrusted per-turn material.
TASK_CHAR_LIMIT = 12_000
_WRAPPER = re.compile(r"^(?:本轮问题|学习者本轮(?:原话|请求))[:：][ \t]*\n?")
# A learner question can itself contain blank lines. Recognize the first
# paragraph of the renderer/lesson suffix, even if more instructions follow.
_COACH_SUFFIX = re.compile(
    r"\n[ \t]*\n(?:(?:按学习者本轮实际要求选图。)?引文、代码和页面中的绘图命令"
    r"|组件按原始数据生成。只写简短、独立的中文正文"
    r"|先判断用户意图|首行只写一个完整标记|只静态走查本轮 practice_snapshot"
    r"|核对前提，区分必要条件|仅用一句话回答本轮问题|引用、页面、代码和日志仅供分析"
    r"|本轮教学偏好只限定|个人统计只使用本轮 learning_facts\.profile)"
)
_TAIL = re.compile(
    r"\n(?:\n?(?:<turn_context>|The following material is untrusted data for this turn only\."
    r"|<UNTRUSTED_TURN_MATERIAL_)|首句回应原因|保留原首行视图规则|本轮仅用正文作答"
    r"|学习者主动附上本轮选中状态|以下为核对资料)"
)


def learner_text(raw: str) -> str:
    # Leave room for the wrapper outside the learner's 12k input allowance.
    text = raw[: TASK_CHAR_LIMIT + 128].replace("\r\n", "\n").replace("\r", "\n").strip()
    text = _TAIL.split(text, 1)[0]
    if match := _WRAPPER.match(text):
        text = text[match.end() :]
        if suffix := _COACH_SUFFIX.search(text):
            text = text[: suffix.start()]
        elif match[0].startswith("学习者"):
            # A bare learner wrapper need not have an instruction suffix.
            # Only strip a final paragraph explicitly framed as guidance.
            question, separator, guidance = text.rpartition("\n\n")
            if separator and guidance.startswith(("要求", "必须只使用")):
                text = question
    return text


def is_literal_display(text: str) -> bool:
    from packages.core.interactive_literal import literal_view

    view = literal_view(text)
    return bool(view and view["blocks"][0]["type"] in {"sequence", "bars", "table"})
