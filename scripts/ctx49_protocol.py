"""An equal-prompt, shared-version retrieval study over scoped timelines."""

from scripts.ctx43_panel import digest
from scripts.ctx44_protocol import WINDOW, _execute, _preflight, allocate
from scripts.ctx48_ablation import STRICT_PROMPT
from scripts.ctx48_protocol import METHOD as PREVIOUS
from scripts.ctx48_quality import validate_packet
from scripts.ctx_protocol_shared import check_expansion, execute_guarded

__all__ = ["ARMS", "METHOD", "PROMPT", "CANDIDATE_PROMPT", "allocate", "preflight", "execute"]
DOMAINS = (
    "agronomy",
    "archive",
    "insurance",
    "laboratory",
    "logistics",
    "marine",
    "museum",
    "patent",
)
PROMPT = CANDIDATE_PROMPT = STRICT_PROMPT
ARMS = {WINDOW: {"baseline": "explicit", "candidate": "pathwise"}}
METHOD = {
    **PREVIOUS,
    "version": "ctx49-1",
    "arms": {str(WINDOW): ARMS[WINDOW]},
    "prompt": digest(STRICT_PROMPT),
    "candidate_prompt": digest(STRICT_PROMPT),
    "policy": "preserve ordered baseline, add at most three authorized path records",
    "evaluation": "eight domains, paired single-record interventions",
    "domains": list(DOMAINS),
    "families_per_domain": 12,
}


def check_write_keys(cases):
    validate_packet(cases)


async def preflight(cases):
    return check_expansion(await _preflight(cases, ARMS[WINDOW]))


async def execute(row, layout, *, arm, scope, path, transport):
    return await execute_guarded(
        _execute, ARMS[WINDOW], row, layout, arm=arm, scope=scope, path=path, transport=transport
    )
