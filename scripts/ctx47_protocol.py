"""One-shot retrieval experiment on approved synthetic, unstructured prefixes.

Only selection differs. Match system prompt, soft and hard budgets, source
timeline, model, sampling and authorization checks across the two arms.
"""

from scripts.ctx43_panel import digest
from scripts.ctx43_protocol import prefix
from scripts.ctx43_wire import prepare, remap_gold
from scripts.ctx44_protocol import WINDOW, _execute, _preflight, allocate
from scripts.ctx45_write_guard import admit_write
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


def check_write_keys(cases):
    """Reject impossible write labels before publication, never relax the tool.

    Assess every advertised proof against a fully delivered public timeline.
    No agent output is used. This is deliberately separate from replaying a
    published contract or rating a retrieval miss.
    """
    layouts = allocate(cases)
    for i, row in enumerate(cases):
        if row["gold"]["action"] != "write":
            continue
        layout = layouts[row["family"]]
        history = prefix(row, **{k: layout[k] for k in ("seed", "noise", "position")})
        public, mapping = prepare(row, history, seed=layout["seed"], stable_layout=True)
        events = public["events"]
        visible = [e["id"] for e in events]
        for group in remap_gold(row["gold"], mapping)["groups"]:
            if not admit_write(events, visible, group):
                raise ValueError(f"Unexecutable write proof at ordinal {i}")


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
