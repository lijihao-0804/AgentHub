"""Content-free shadow observations for the actual, authorized model handoff.

No prompt additions, source retrieval or policy decisions. A typed observation is a
literal match in a frozen delivery, never a statement of real-world correctness.
"""

import json
import re

from packages.agent_runtime.context.evidence_shadow import shadow
from packages.agent_runtime.evaluation_evidence import binding_key, visible_receipt
from packages.agent_runtime.evidence_registry import (
    RAG_EVIDENCE_TOOL_IDENTITIES,
    visible_evidence_registry,
)

_COUNTS = frozenset(
    {
        "before_budget",
        "delivered",
        "citations",
        "unknown_citations",
        "fields",
        "supported",
        "missing",
        "unbound",
        "wrong_value",
        "not_parsed",
    }
)
_SCHEMA = "rag-delivery-v1"
_NAME = r"[\w-]{1,64}"
_ASK = re.compile(rf"({_NAME})\.({_NAME})")
_FACT = re.compile(rf"({_NAME})\.({_NAME})\s*=\s*([^\[\]\r\n;；|=]{{1,256}})")
_REF = re.compile(r"\[((?:T[0-9a-f]{20})?R[0-9]{1,12}E[0-9]{1,12})\]")
_REPLY = re.compile(_FACT.pattern + r"\s*" + _REF.pattern)


def aggregate(value):
    """Only release an exact numeric schema, including when reading a checkpoint."""
    if type(value) is not dict or value.keys() != _COUNTS | {"schema", "format"}:
        return None
    if value["schema"] != _SCHEMA or value["format"] not in ("compact", "legacy"):
        return None
    if any(type(value[k]) is not int or not 0 <= value[k] <= 16_384 for k in _COUNTS):
        return None
    if (
        value["delivered"] > value["before_budget"]
        or value["unknown_citations"] > value["citations"]
        or sum(value[k] for k in ("supported", "missing", "unbound", "wrong_value", "not_parsed"))
        != value["fields"]
    ):
        return None
    return dict(value)


def _facts(query, answer, registry, visible, workspace, actor, counts):
    # Explicit field probes only. Do not derive requirements from an answer.
    if not re.fullmatch(rf"{_ASK.pattern}(?:[,，] ?{_ASK.pattern}){{0,31}}[?？]", query.strip()):
        return
    asks = set(_ASK.findall(query))
    if not asks or len(asks) > 32:
        return
    counts["fields"] = len(asks)
    records = []
    for identifier, entry in registry.items():
        # The provider has no say in authority, versions or visibility. Use
        # a single equal snapshot generation. Conflicting literals abstain.
        if entry["record"].get("origin", "RAW") != "RAW":
            continue
        for i, line in enumerate(entry["record"]["snippet"].splitlines()):
            match = _FACT.fullmatch(line.strip())
            if not match or match.groups()[:2] not in asks:
                continue
            obj, slot, val = match.groups()
            records.append(
                dict(
                    workspace=workspace,
                    actor=actor,
                    object_id=obj,
                    slot=slot,
                    id=f"{identifier}:{i}",
                    version=1,
                    effective=0,
                    state="issued",
                    value=val.strip(),
                )
            )
    answers = {}
    for line in answer.splitlines():
        match = _REPLY.fullmatch(line.strip())
        if match:
            obj, slot, value, ref = match.groups()
            answers.setdefault((obj, slot), []).append((value.strip(), ref))
    for obj, slot in asks:
        hits = answers.get((obj, slot), [])
        if len(hits) != 1:
            counts["not_parsed"] += 1
            continue
        value, ref = hits[0]
        rows = [r for r in records if (r["object_id"], r["slot"]) == (obj, slot)]
        ids = [r["id"] for r in rows if r["id"].partition(":")[0] in visible]
        matches = [k for k in ids if k.partition(":")[0] == ref]
        result = shadow(
            rows,
            workspace=workspace,
            actor=actor,
            object_id=obj,
            as_of=0,
            routes=[[slot]],
            visible=ids,
            cited=matches[:1],
            claims={slot: value},
        )
        if not result["ready"]:
            counts["missing"] += 1
        elif not result["admissible"]:
            counts["unbound"] += 1
        elif not result["all_bound"]:
            counts["wrong_value"] += 1
        else:
            counts["supported"] += 1


def _legacy_count(messages):
    n = 0
    for msg in messages:
        if msg.role == "tool" and msg.name in RAG_EVIDENCE_TOOL_IDENTITIES:
            payload = json.loads(msg.content)
            data = payload.get("data", payload)
            results = data.get("results", ())
            if type(results) is list:
                n += len(results)
    return n


def delivery_observation(context, run, before, request, answer):
    """Observe only requests after the ordinary auth and model budget gates."""
    try:
        if (
            str(run.workspace_id) != context.workspace_id
            or not context.user_id
            or not {"knowledge_run", "tool_run"} <= context.permissions
        ):
            return {}
        messages = before["messages"]
        if not any(m.role == "tool" and m.name in RAG_EVIDENCE_TOOL_IDENTITIES for m in messages):
            return {}
        counts = dict.fromkeys(_COUNTS, 0)
        registry = before.get("rag_evidence_registry") or {}
        if registry:
            binding = dict(workspace_id=run.workspace_id, run_id=run.id)
            allowed = {
                binding_key(run.workspace_id, run.id, f["knowledge_base_id"], f["snapshot_id"])
                for f in run.effective_knowledge_snapshots
            }
            for current in (messages, request.messages):
                receipt = visible_receipt(current, registry, **binding)
                if receipt is None or any(
                    item["binding"] not in allowed for item in receipt["items"]
                ):
                    return {}
            pre = visible_evidence_registry(messages, registry)
            post = visible_evidence_registry(request.messages, registry)
            if not post.keys() <= pre.keys():
                return {}
            refs = set(_REF.findall(answer))
            counts.update(
                before_budget=len(pre),
                delivered=len(post),
                citations=len(refs),
                unknown_citations=len(refs - post.keys()),
                format="compact",
            )
            query = next((m.content for m in reversed(request.messages) if m.role == "user"), "")
            _facts(query, answer, pre, post, context.workspace_id, context.user_id, counts)
        else:
            counts.update(
                before_budget=_legacy_count(messages),
                delivered=_legacy_count(request.messages),
                format="legacy",
            )
        counts["schema"] = _SCHEMA
        checked = aggregate(counts)
        return {"rag_delivery": checked} if checked else {}
    except Exception:
        # Observation never changes the answer, logs content, or retries a generation.
        return {}
