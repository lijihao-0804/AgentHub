"""One-shot retrieval experiment on approved synthetic, unstructured prefixes.

Only selection differs. Match system prompt, soft and hard budgets, source
timeline, model, sampling and authorization checks across the two arms.
"""

from scripts.ctx43_panel import digest
from scripts.ctx44_protocol import WINDOW, _execute, _preflight, allocate
from scripts.ctx46_protocol import CANDIDATE_PROMPT
from scripts.ctx46_protocol import METHOD as PREVIOUS

__all__ = ["ARMS", "METHOD", "PROMPT", "CANDIDATE_PROMPT", "allocate", "preflight", "execute"]
PROMPT = CANDIDATE_PROMPT
ARMS = {WINDOW: {"baseline": "resolved", "candidate": "adaptive"}}
METHOD = {
    **PREVIOUS,
    "version": "ctx47-1",
    "arms": {str(WINDOW): ARMS[WINDOW]},
    "prompt": digest(PROMPT),
    "candidate_prompt": digest(CANDIDATE_PROMPT),
    "policy": "linked selection vs bounded bridge expansion, same instructions and model",
    "families_per_domain": 16,
}


async def preflight(cases):
    contracts = await _preflight(cases, ARMS[WINDOW])
    for before, after in zip(contracts[::2], contracts[1::2], strict=True):
        if before["prefix"] != after["prefix"] or before["size"] > after["size"]:
            raise ValueError("Unpaired history or dropped evidence")
    return contracts


async def execute(row, layout, *, arm, scope, path, transport):
    return await _execute(
        row,
        layout,
        arm=arm,
        scope=scope,
        path=path,
        transport=transport,
        policies=ARMS[WINDOW],
        guard=True,
    )
