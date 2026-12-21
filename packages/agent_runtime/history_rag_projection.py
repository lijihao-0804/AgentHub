"""Turn already projected search records into a separately authorized history view."""

from __future__ import annotations

import json
from dataclasses import replace
from uuid import UUID

from packages.agent_runtime.rag_evidence import EVIDENCE_FORMAT
from packages.knowledge.evidence_plan import assemble_evidence_plan
from packages.model_gateway.contracts import ModelMessage


def history_search_view(
    message: ModelMessage, payload: dict, *, run_id: UUID, ordinal: int
) -> tuple[ModelMessage, dict]:
    """Use only delivered pairs. Never fill a gap from raw retrieval candidates."""
    data = payload.get("data")
    if (
        message.role != "tool"
        or message.name != "search_knowledge"
        or payload.get("evidence_format") != EVIDENCE_FORMAT
        or payload.get("status") != "SUCCESS"
        or payload.get("trust") != "UNTRUSTED"
        or type(payload.get("truncated")) is not bool
        or not isinstance(data, dict)
        or set(data) != {"results", "evidence_refs"}
        or not isinstance(data["results"], list)
        or len(data["results"]) > 10
        or any(
            not isinstance(record, dict) or record.get("origin", "RAW") != "RAW"
            for record in data["results"]
        )
    ):
        raise ValueError("Invalid historical search exchange")
    # Count down from the opposite end of the handle space so an interleaved
    # compact/Wiki call retains its original model-visible numbering.
    plan = assemble_evidence_plan(
        data["results"],
        data["evidence_refs"],
        budget=64_000,
        estimator=lambda text: len(text.encode("utf-8")),
        citation_prefix=f"T{run_id.hex[:20]}R{99_999 - ordinal:05d}E",
    )
    if plan is None or plan.dropped or len(plan.registry) != len(data["results"]):
        raise ValueError("Incomplete historical search pairing")
    view = {**plan.payload, "truncated": payload["truncated"]}
    content = json.dumps(view, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return replace(message, content=content), plan.registry
