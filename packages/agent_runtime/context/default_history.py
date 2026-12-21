"""Authorization-only source bindings for threads without an opt-in transcript."""

from __future__ import annotations

from collections.abc import Mapping

from packages.core.canonical.json_hash import canonical_json_hash
from packages.tools.projections import evidence_refs

DEFAULT_SOURCES = "default_sources_v1"
_MAX_REFS = 640  # At most 64 calls of ten references, including inherited sources.


def add_sources(registry, refs):
    """Union only the four public identity fields. Never persist a partial proof."""
    if not refs:
        return
    entry = registry.setdefault(DEFAULT_SOURCES, {"refs": []})
    if entry.get("blocked"):
        return
    values = entry["refs"]
    for ref in refs:
        if ref not in values:
            if len(values) >= _MAX_REFS or not evidence_refs({"evidence_refs": [ref]}):
                registry[DEFAULT_SOURCES] = {"blocked": True}
                return
            values.append(dict(ref))


def inherit_sources(registry, inherited):
    entry = inherited.get(DEFAULT_SOURCES)
    if entry:
        if entry.get("blocked"):
            registry[DEFAULT_SOURCES] = {"blocked": True}
        else:
            add_sources(registry, entry["refs"])


def record_read(registry, name, data):
    """Retain a conservative superset before budget eviction and checkpoint compaction."""
    rows = data.get("results") if isinstance(data, Mapping) else None
    refs = data.get("evidence_refs") if isinstance(data, Mapping) else None
    if rows == refs == []:
        return
    if (
        name != "search_knowledge"
        or not isinstance(rows, list)
        or not isinstance(refs, list)
        or len(rows) != len(refs)
        or list(evidence_refs(data)) != refs
        or any(
            not isinstance(row, Mapping)
            or row.get("chunk_id") != ref["chunk_id"]
            or row.get("document_revision_id") != ref["document_revision_id"]
            or row.get("snapshot_id", ref["snapshot_id"]) != ref["snapshot_id"]
            for row, ref in zip(rows, refs, strict=True)
        )
    ):
        # A Wiki publication requires more than a raw document reference.
        registry[DEFAULT_SOURCES] = {"blocked": True}
        return
    add_sources(registry, refs)


def seal_sources(run, turn_id, question, registry):
    """Bind the reference list to this completed turn without copying its text."""
    entry = registry.get(DEFAULT_SOURCES)
    refs = entry.get("refs") if isinstance(entry, dict) else None
    if (
        not isinstance(refs, list)
        or not 0 < len(refs) <= _MAX_REFS
        or set(registry) != {DEFAULT_SOURCES}
        or set(entry) != {"refs"}
        or any(evidence_refs({"evidence_refs": [ref]}) != (ref,) for ref in refs)
    ):
        return {DEFAULT_SOURCES: {"blocked": True}}
    digest = canonical_json_hash(
        [
            DEFAULT_SOURCES,
            str(run.id),
            str(turn_id),
            question,
            run.final_output,
            run.effective_knowledge_snapshots,
            refs,
        ]
    )
    return {DEFAULT_SOURCES: {"refs": refs, "digest": digest}}


def verify_sources(turn, run):
    registry = run.thread_history_evidence_registry
    entry = registry[DEFAULT_SOURCES]
    if not isinstance(entry, dict) or not entry.get("digest"):
        raise ValueError("Missing default history proof")
    expected = seal_sources(
        run, turn.id, turn.user_input, {DEFAULT_SOURCES: {"refs": entry.get("refs")}}
    )
    if expected != registry or run.thread_history_transcript is not None:
        raise ValueError("Inconsistent default history proof")
    return expected
