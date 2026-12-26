"""Pre-registered v4.5: same answer policy, delivery and proof as distinct checks."""

from scripts.ctx43_panel import digest
from scripts.ctx43_trial import PROMPT
from scripts.ctx44_protocol import METHOD as PREVIOUS
from scripts.ctx44_protocol import WINDOW, _execute, _preflight, allocate

__all__ = ["ARMS", "METHOD", "PROMPT", "allocate", "preflight", "execute"]
ARMS = {WINDOW: {"baseline": "state", "candidate": "linked"}}
METHOD = {
    **PREVIOUS,
    "version": "ctx45-1",
    "arms": {str(WINDOW): ARMS[WINDOW]},
    "prompt": digest(PROMPT),
    "candidate_prompt": digest(PROMPT),
    "policy": "one original prompt; select linked evidence vs state",
    "write_proof": "both arms need delivered signed categories and live authority",
    "families_per_domain": 20,
    "release": "no automatic switch; require stable all3 and domain performance",
}


async def preflight(cases):
    return await _preflight(cases, ARMS[WINDOW])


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
