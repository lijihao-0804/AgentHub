"""An equal-prompt, shared-version fact binding study over scoped timelines."""

from scripts.ctx43_panel import digest
from scripts.ctx44_protocol import WINDOW, _execute, _preflight, allocate
from scripts.ctx48_ablation import STRICT_PROMPT
from scripts.ctx48_protocol import METHOD as PREVIOUS
from scripts.ctx48_quality import validate_packet

__all__ = ["ARMS", "METHOD", "PROMPT", "CANDIDATE_PROMPT", "allocate", "preflight", "execute"]
DOMAINS = (
    "astronomyclub",
    "aviary",
    "carton",
    "fermentation",
    "gemology",
    "geodesy",
    "glaciology",
    "lighting",
    "limnology",
    "mariculture",
    "masonry",
    "papyrology",
    "photogrammetry",
    "silviculture",
    "stagecraft",
    "weavingarts",
)
PROMPT = CANDIDATE_PROMPT = STRICT_PROMPT
ARMS = {WINDOW: {"baseline": "pathwise", "candidate": "factbound"}}
METHOD = {
    **PREVIOUS,
    "version": "ctx50-1",
    "arms": {str(WINDOW): ARMS[WINDOW]},
    "prompt": digest(STRICT_PROMPT),
    "candidate_prompt": digest(STRICT_PROMPT),
    "policy": "keep pathwise, add up to four authorized records, bind answer references",
    "evaluation": "sixteen domains, paired single-record interventions",
    "domains": list(DOMAINS),
    "families_per_domain": 4,
}


def check_write_keys(cases):
    validate_packet(cases)


async def preflight(cases):
    contracts = await _preflight(cases, ARMS[WINDOW])
    for before, after in zip(contracts[::2], contracts[1::2], strict=True):
        if (
            before["prefix"] != after["prefix"]
            or before["size"] > after["size"]
            or (before["context"] == after["context"]) != (before["wire"] == after["wire"])
            or (before["wire"] == after["wire"]) != (before["size"] == after["size"])
        ):
            raise ValueError("Inconsistent context expansion")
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
