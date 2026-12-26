"""Private, run-scoped evidence for the final admitted evaluation request."""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from uuid import UUID

from packages.agent_runtime.evidence_registry import (
    RAG_EVIDENCE_TOOL_IDENTITIES,
    RESEARCH_TOOL,
    visible_evidence_registry,
)
from packages.core.canonical.json_hash import canonical_json_hash
from packages.knowledge.evidence_plan import EVIDENCE_VIEW_FORMAT
from packages.model_gateway.contracts import ModelMessage

_SCHEMA = "visible-v1"
_DIGEST = re.compile("[0-9a-f]{64}")


def _identity(value: str | UUID) -> str:
    if isinstance(value, UUID):
        return str(value)
    if not isinstance(value, str) or not value or value.strip() != value:
        raise ValueError("Invalid evaluation evidence identity")
    return value


def _key(workspace_id, run_id, purpose, **fields) -> str:
    return canonical_json_hash(
        {
            "schema": _SCHEMA,
            "purpose": purpose,
            "workspace_id": _identity(workspace_id),
            "run_id": _identity(run_id),
            **{k: _identity(v) for k, v in fields.items()},
        }
    )


def binding_key(workspace_id, run_id, kb_id, snapshot_id) -> str:
    return _key(workspace_id, run_id, "binding", knowledge_base_id=kb_id, snapshot_id=snapshot_id)


def chunk_key(workspace_id, run_id, chunk_id) -> str:
    return _key(workspace_id, run_id, "chunk", chunk_id=chunk_id)


def _unique_object(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("Ambiguous evidence view")
    return result


def visible_receipt(
    messages: Sequence[ModelMessage], registry: Mapping | None, *, workspace_id, run_id
) -> dict | None:
    """Hash only complete RAW records present in the supplied request, in delivery order.

    An explicit empty registry can prove an empty view. An absent registry,
    an unsupported envelope or one unverified record invalidates the whole receipt.
    Never use assistant text, tool-call arguments or unadmitted registry entries.
    """
    try:
        if not isinstance(registry, Mapping) or not isinstance(messages, (tuple, list)):
            return None
        workspace_id, run_id = _identity(workspace_id), _identity(run_id)
        for message in messages:
            if message.role != "tool":
                continue
            if message.name == RESEARCH_TOOL:
                # Delegation can also contain summaries outside its nested evidence view.
                return None
            if message.name not in RAG_EVIDENCE_TOOL_IDENTITIES:
                continue
            payload = json.loads(message.content, object_pairs_hook=_unique_object)
            # The shared registry validator intentionally skips non-compact tools.
            # Their presence cannot be recorded as a verified empty compact view.
            if payload.get("evidence_format") != EVIDENCE_VIEW_FORMAT:
                return None
            if message.name == "query_wiki" and any(
                item.get("origin") != "RAW" for item in payload["results"]
            ):
                return None

        visible = visible_evidence_registry(messages, registry)
        items = []
        seen = set()
        revisions = {}
        for entry in visible.values():
            ref, record = entry["reference"], entry["record"]
            if record.get("origin", "RAW") != "RAW":
                return None
            kb, snapshot = ref["knowledge_base_id"], ref["snapshot_id"]
            chunk, revision = ref["chunk_id"], ref["document_revision_id"]
            if revisions.setdefault(chunk, (kb, revision)) != (kb, revision):
                return None
            identity = (kb, snapshot, chunk)
            if identity not in seen:
                seen.add(identity)
                items.append(
                    {
                        "binding": binding_key(workspace_id, run_id, kb, snapshot),
                        "chunk": chunk_key(workspace_id, run_id, chunk),
                        "revision": _key(
                            workspace_id, run_id, "revision", document_revision_id=revision
                        ),
                    }
                )
        return {"schema": _SCHEMA, "items": items}
    except Exception:
        # Optional evidence must never change generation, expose source data in
        # logs or downgrade the runtime's own independent admission checks.
        return None


def validated_receipt(value: object) -> dict | None:
    """Allow only this exact digest-only shape through the internal step writer."""
    if (
        type(value) is not dict
        or value.keys() != {"schema", "items"}
        or value["schema"] != _SCHEMA
        or type(value["items"]) is not list
    ):
        return None
    items = []
    for item in value["items"]:
        if (
            type(item) is not dict
            or item.keys() != {"binding", "chunk", "revision"}
            or any(type(v) is not str or not _DIGEST.fullmatch(v) for v in item.values())
        ):
            return None
        items.append(dict(item))
    return {"schema": _SCHEMA, "items": items}
