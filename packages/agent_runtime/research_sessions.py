"""Run-local, JSON-only research memory. Locks never enter checkpoints."""

import asyncio
import hashlib
import json
import re
import time
from weakref import WeakValueDictionary

from packages.agent_runtime.subagent_contract import ResearchReport

SESSION_LIMIT = 12
SESSION_TTL = 1800


class ResearchSessions:
    def __init__(self, entries, owner="standalone", locks=None):
        self.entries = entries
        self.owner = owner
        self.locks = locks if locks is not None else WeakValueDictionary()
        self.prune()

    def lock(self, key):
        return self.locks.setdefault(key, asyncio.Lock())

    def prune(self):
        now = time.time()
        for key, value in list(self.entries.items()):
            if value["owner"] != self.owner or value["expires"] <= now:
                del self.entries[key]
        while len(self.entries) > SESSION_LIMIT:
            del self.entries[min(self.entries, key=lambda k: self.entries[k]["expires"])]

    def lookup(self, key, role):
        self.prune()
        entry = self.entries.get(key)
        return entry if entry and entry["role"] == role else None

    def save(self, key, role, turns, sources, *, bindings=None):
        self.entries[key] = dict(
            owner=self.owner,
            role=role,
            expires=time.time() + SESSION_TTL,
            turns=turns[-3:],
            sources=dict(list(sources.items())[-12:]),
            bindings=dict(bindings or {}),
        )
        self.prune()


def collect_sources(data, sources, *, fingerprint=False, retrieval=False):
    """A conflicting ID stays unusable, even when the original is observed again."""

    def walk(node, depth):
        if depth > 4:
            return
        if isinstance(node, dict):
            keys = ("chunk_id",) if retrieval else ("paper_id", "chunk_id", "evidence_id")
            refs = [node.get(key) for key in keys]
            if any(isinstance(ref, str) and ref.strip() for ref in refs):
                # An ID-only reference list is not another source record.
                fields = {
                    k: v
                    for k, v in node.items()
                    if type(v) in (str, int, float)
                    and not str(k).endswith("_id")
                    and k not in {"trust", "data_trust", "truncated"}
                }
                if fields:
                    text = json.dumps(
                        node if fingerprint else fields,
                        ensure_ascii=False,
                        sort_keys=True,
                        default=str,
                    )
                    if fingerprint:
                        # Bind before compaction, including provenance and text past the cap.
                        text = hashlib.sha256(text.encode()).hexdigest()
                    for ref in refs:
                        if not isinstance(ref, str) or not 0 < len(ref.strip()) <= 256:
                            continue
                        key = ref.strip()
                        if key in sources:
                            if sources[key] != text:
                                sources[key] = None
                        elif len(sources) < 64:
                            sources[key] = text
            if retrieval:
                # Only the paired result row can establish an identity. A
                # locator or other nested metadata is not another source.
                return
            for value in node.values():
                walk(value, depth + 1)
        elif isinstance(node, (list, tuple)):
            for value in node:
                walk(value, depth + 1)

    walk(data.get("results", []) if retrieval else data, 0)


class ResearchEvidence:
    """Separate immutable source identity, admitted observations and reusable memory."""

    def __init__(self, previous):
        self.bindings = dict(previous.get("bindings", {}))
        # Old checkpoints can restore the conversation, but carry no proof
        # that their raw sources were admitted or free of conflicts.
        self.retained = {
            ref: record
            for ref, record in previous.get("sources", {}).items()
            if self.bindings.get(ref)
        }
        self.candidates = {}
        self.visible = {}

    def observe(self, raw, compacted, *, retrieval=False):
        collect_sources(raw, self.bindings, fingerprint=True, retrieval=retrieval)
        collect_sources(compacted, self.candidates, retrieval=retrieval)
        self.retained = {key: text for key, text in self.retained.items() if self.bindings.get(key)}

    def revoke_conflicts(self, sessions, sid):
        # A failed follow-up must not resurrect an earlier conflicting version.
        # Replace the entry rather than mutating a restored MA-08 checkpoint.
        previous = sessions.entries.get(sid)
        if previous and any(value is None for value in self.bindings.values()):
            sessions.entries[sid] = {
                **previous,
                "bindings": dict(self.bindings),
                "sources": {
                    key: text for key, text in previous["sources"].items() if self.bindings.get(key)
                },
            }

    def admit(self, messages):
        # Only whole records in this generation can support its answer. A projected
        # prefix must never become a new metric (for example 9 instead of 91%).
        visible = {}
        for message in messages:
            if message.role not in {"tool", "user"}:
                continue
            try:
                payload = json.loads(message.content or "null")
            except ValueError:
                continue
            if message.role == "tool":
                offered = {}
                collect_sources(payload, offered)
                expected = self.candidates
            elif isinstance(payload, dict) and isinstance(payload.get("untrusted_history"), dict):
                offered = payload["untrusted_history"].get("sources")
                if not isinstance(offered, dict):
                    continue
                expected = self.retained
            else:
                continue
            for key, text in offered.items():
                if text and self.bindings.get(key) and expected.get(key) == text:
                    visible[key] = text
        self.visible = visible
        self.retained.update({key: text for key, text in visible.items() if len(text) <= 2000})


def _supports_metric(record, name, value):
    """Require the label and the complete quantity in one field or named measurement."""
    fields = json.loads(record)
    label = name.casefold()
    measurements = []
    for key, raw in fields.items():
        field = fields.get("metric", fields.get("name", "")) if key == "value" else key
        if str(field).strip().casefold() != label:
            continue
        unit = str(fields.get(f"{key}_unit", fields.get("unit", ""))).strip()
        exact = str(raw).strip()
        if unit and not exact.endswith(unit):
            measurements.append(value in {exact + unit, exact + " " + unit})
        else:
            measurements.append(value == exact)
    if measurements:
        return all(measurements)
    # No substring matches inside another label, signed number, decimal or unit.
    # Numeric values without units must end at a delimiter, not before a unit.
    boundary = r"(?=$|[\n;。；，)]|[.,](?!\d))"
    if re.search(r"[^\d.+-]$", value):
        boundary = r"(?=$|[\s;,。；，)]|\.(?!\d))"
    pattern = (
        r"(?<![\w.-])(?i:" + re.escape(name) + r")"
        r"(?:[ \t]*[:=：][ \t]*|[ \t]+(?:is[ \t]+)?)" + re.escape(value) + boundary
    )
    return any(
        re.search(pattern, text)
        for key, text in fields.items()
        if key in {"text", "abstract", "content", "body", "snippet", "title", "description"}
        and isinstance(text, str)
    )


def validate_report(text, sources):
    # Legacy prose can be surfaced only as unconfirmed, never as a verified claim.
    text = text.strip().lstrip("\ufeff").lstrip()
    if not text.startswith(("{", "[", "`", "~~~json")) and text:
        return {
            "report_status": "UNCONFIRMED",
            "report": {
                "conclusion": None,
                "metrics": [],
                "evidence_refs": [],
                "unconfirmed": [text[:1200]],
            },
        }
    report = ResearchReport.model_validate_json(text)
    refs = set(report.evidence_refs)
    if report.conclusion is None and not refs and not report.metrics and report.unconfirmed:
        return {"report_status": "UNCONFIRMED", "report": report.model_dump()}
    if not report.conclusion or not refs or not all(sources.get(ref) for ref in refs):
        raise ValueError("Missing or unknown evidence")
    for metric in report.metrics:
        if not set(metric.evidence_refs).issubset(refs) or not all(
            _supports_metric(sources[ref], metric.name, metric.value)
            for ref in metric.evidence_refs
        ):
            raise ValueError("Unsupported metric")
    return {"report_status": "VALIDATED", "report": report.model_dump()}
