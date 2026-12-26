"""Attach only a verified precondition, never a proposed decision or target."""

import json
from dataclasses import replace

from scripts.ctx43_budget import admit, estimate
from scripts.ctx43_panel import digest

HINT = (
    " 操作核对：当前许可与所请求操作匹配，所需字段有现行记录。"
    "这还不是提交回执。先判断本轮是否要求实际办理并核对每项依据。"
    "如确实应执行，提议write并引用授权及各必要事实，value为空。明确禁止用deny，缺证用unknown。"
)


def advise(messages, *, window, reserve):
    """Keep exactly the same delivered evidence or abstain from adding advice."""
    if not messages or messages[0]["role"] != "system":
        raise ValueError("Missing operation instructions")
    proposed = [dict(messages[0], content=messages[0]["content"] + HINT), *messages[1:]]
    if (
        len(json.dumps(proposed, ensure_ascii=False, separators=(",", ":")).encode()) > 6000
        or estimate(proposed) > window - reserve
    ):
        return messages, False
    return admit(proposed, window=window, reserve=reserve)[0], True


def paired_fingerprints(scope, ordinal, messages, prior):
    """Synthetic pair equality only. Never use these tags for execution or access."""
    pair = replace(scope, run="ctx48-pair-" + str(ordinal))
    return {
        name + "_digest": pair.ref("equality:" + name + ":" + digest(value))
        for name, value in (
            ("evidence", messages[1:-1]),
            ("prior", prior),
            ("prompt", messages),
        )
    }
