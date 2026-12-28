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


def align_local_history(transcript, registry, delivered, *, run_id):
    """Only the latest tool batch is awaiting its first successful model delivery."""
    messages, entries = list(transcript), dict(registry)
    actual = {
        m.tool_call_id: m for m in delivered if m.role == "tool" and m.name == "search_knowledge"
    }
    for i in reversed(range(len(messages))):
        old = messages[i]
        if old.role != "tool":
            break
        if old.name != "search_knowledge":
            continue
        source = actual.get(old.tool_call_id)
        try:
            prior = json.loads(old.content)
            if not isinstance(prior, dict):
                raise ValueError("Invalid historical tool view")
            if prior.get("evidence_format") != "rag_view_v1":
                continue
            if source is None:
                raise ValueError("Missing admitted tool exchange")
            admitted = json.loads(source.content)
            if not isinstance(admitted, dict):
                raise ValueError("Invalid delivered tool view")
            _, replacements = history_search_view(source, admitted, run_id=run_id, ordinal=i)
            kept = [
                item for item in prior["results"] if entries[item["id"]] in replacements.values()
            ]
            if [entries[item["id"]] for item in kept] != list(replacements.values()):
                raise ValueError("Changed source")
        except (ValueError, TypeError, KeyError, RecursionError):
            # A non-replayable exchange must never become a new successful search.
            messages[i] = replace(old, content='{"truncated":true}')
            continue
        if kept != prior["results"]:
            for item in prior["results"]:
                if item not in kept:
                    del entries[item["id"]]
            messages[i] = replace(
                old, content=json.dumps({**prior, "results": kept, "truncated": True},
                                        ensure_ascii=False, sort_keys=True, separators=(",", ":"))
            )
    return messages, entries
