"""Matched evidence, paired prompts. Keep the model and the state transition fixed."""

from scripts.ctx43_panel import digest
from scripts.ctx44_protocol import WINDOW, _execute, _preflight, allocate
from scripts.ctx46_protocol import CANDIDATE_PROMPT as PROMPT
from scripts.ctx47_protocol import METHOD as PREVIOUS
from scripts.ctx48_quality import validate_packet
from scripts.ctx48_reasoning import PROMPT as CANDIDATE_PROMPT

__all__ = ["ARMS", "METHOD", "PROMPT", "CANDIDATE_PROMPT", "allocate", "preflight", "execute"]

ARMS = {WINDOW: {"baseline": "matched", "candidate": "composed"}}
METHOD = {
    **PREVIOUS,
    "version": "ctx48-1",
    "arms": {str(WINDOW): ARMS[WINDOW]},
    "prompt": digest(PROMPT),
    "candidate_prompt": digest(CANDIDATE_PROMPT),
    "policy": "adaptive retrieval, identical ordered evidence, distinct decision instructions",
    "admission": "gold-world-controls-v1",
}


def check_write_keys(cases):
    validate_packet(cases)


async def preflight(cases):
    contracts = await _preflight(cases, ARMS[WINDOW])
    for before, after in zip(contracts[::2], contracts[1::2], strict=True):
        if (
            before["prefix"] != after["prefix"]
            or before["context"] != after["context"]
            or before["wire"] == after["wire"]
            or before["size"] >= after["size"]
        ):
            raise ValueError("Unmatched evidence or prompts")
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
