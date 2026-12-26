"""Paired ablation after linked retrieval: decision first, proof reuse last."""

from scripts.ctx43_panel import digest
from scripts.ctx43_trial import PROMPT
from scripts.ctx44_protocol import WINDOW, _execute, _preflight, allocate
from scripts.ctx45_protocol import METHOD as PREVIOUS

__all__ = ["ARMS", "METHOD", "PROMPT", "CANDIDATE_PROMPT", "allocate", "preflight", "execute"]

# Keep the same output types, ordering, refusal rule and authority model.
CANDIDATE_PROMPT = PROMPT + (
    "先查适用范围：条件不覆盖所问时点或同效记录冲突未解，一律unknown。"
    "其余按标识跨记录串联，必要条件可逐条证明就回答。仅引所需各跳，已给前提不向前追溯。"
)
ARMS = {WINDOW: {"baseline": "linked", "candidate": "resolved"}}
METHOD = {
    **PREVIOUS,
    "version": "ctx46-1",
    "arms": {str(WINDOW): ARMS[WINDOW]},
    "prompt": digest(PROMPT),
    "candidate_prompt": digest(CANDIDATE_PROMPT),
    "policy": "linked projection with a shared admission bound, compose before abstaining",
    "families_per_domain": 22,
}


async def preflight(cases):
    bounds = await _preflight(cases, ARMS[WINDOW])
    for control, treatment in zip(bounds[::2], bounds[1::2], strict=True):
        if control["context"] != treatment["context"]:
            raise ValueError("paired evidence delivery changed")
    return bounds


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
