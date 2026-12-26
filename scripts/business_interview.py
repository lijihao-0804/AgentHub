"""Replay the same short signed-brief task with frozen and current selectors.

No raw source outside the interview projection. The historical selector is
loaded only from the reviewed commit at the experiment boundary.
"""

from __future__ import annotations

from dataclasses import dataclass
from types import ModuleType
from uuid import UUID

from packages.agent_runtime.turn_material import TurnMaterial, prepare_material
from packages.core import project_material as current
from packages.model_gateway.contracts import ModelMessage
from scripts.coach_publish import COACH_SYSTEM_PROMPT
from scripts.ctx43_budget import admit

HISTORICAL = "4fa9e1d8506dfb2b1a9315b866cbb79b23920717"
WINDOW = 1536
RESERVE = 160


@dataclass(frozen=True, repr=False)
class TrialTurn:
    messages: list[dict[str, str]]
    evidence: object
    selector: ModuleType

    def finish(self, draft: str) -> str:
        if not draft or not draft.strip():
            return ""
        result = self.selector.cited_probe(self.evidence, draft)
        prefix = "".join(f"【{s.label}】" for s in self.evidence.sources)
        if not result.startswith(prefix) or not prefix:
            raise ValueError("Missing source mapping")
        return result


def project_turn(arm: str, brief: str, *, run_id: UUID, historical: ModuleType | None = None):
    """Use only model-visible input. Gold annotations are never an argument."""
    if arm == "A":
        if historical is None or getattr(historical, "source_sha", None) != HISTORICAL:
            raise ValueError("Missing frozen control")
        api = historical
        record = api.select_evidence(api.parse_material(brief))
    elif arm in ("B", "C"):
        api = current
        record = api.interview_evidence(
            api.parse_material(brief), strategy="current" if arm == "B" else "progressive"
        )
    else:
        raise ValueError("Invalid arm")
    material = TurnMaterial(
        run_id,
        api.selection_data(record),
        model_task=api.selection_task(record),
        project_source=record if api is current else None,
    )
    if api.PROJECT_REQUEST != current.PROJECT_REQUEST:
        raise ValueError("Incompatible replay")
    messages = prepare_material(
        [ModelMessage("system", COACH_SYSTEM_PROMPT), ModelMessage("user", api.PROJECT_REQUEST)],
        material,
        run_id=run_id,
    )
    visible, _ = admit(
        [{"role": m.role, "content": m.content} for m in messages], window=WINDOW, reserve=RESERVE
    )
    return TrialTurn(visible, record, api)
