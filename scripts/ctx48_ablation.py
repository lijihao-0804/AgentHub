"""Opt-in follow-up arms, never a change to a frozen experiment."""

from scripts.ctx44_protocol import _execute, _preflight
from scripts.ctx48_reasoning import PROMPT

STRICT_PROMPT = PROMPT + (
    " 输出前按动作核对字段。answer 的 value 必须是非空答案。"
    'write、check、deny、unknown 的 value 必须严格为 ""，'
    "不要填操作名、对象、状态、原因或数值。每个动作都须有非空 refs。"
)
ARMS = {name: name for name in ("matched", "composed", "explicit", "expanded")}


async def preflight(cases):
    contracts = await _preflight(cases, ARMS)
    for i in range(0, len(contracts), len(ARMS)):
        batch = contracts[i : i + len(ARMS)]
        a, b, c, d = batch
        if (
            tuple(x["arm"] for x in batch) != tuple(ARMS)
            or len({x["prefix"] for x in batch}) != 1
            or a["context"] != b["context"]
            or b["context"] != c["context"]
            or len({x["wire"] for x in (a, b, c)}) != 3
            or (c["context"] == d["context"]) != (c["wire"] == d["wire"])
        ):
            raise ValueError("Unmatched follow-up evidence")
    return contracts


async def execute(row, layout, *, arm, scope, path, transport):
    return await _execute(
        row,
        layout,
        arm=arm,
        scope=scope,
        path=path,
        transport=transport,
        policies=ARMS,
        guard=True,
    )
