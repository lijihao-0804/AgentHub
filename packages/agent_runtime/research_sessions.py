"""Run-local, JSON-only research memory. Locks never enter checkpoints."""

import asyncio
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

    def save(self, key, role, turns, sources):
        self.entries[key] = dict(
            owner=self.owner,
            role=role,
            expires=time.time() + SESSION_TTL,
            turns=turns[-3:],
            sources=dict(list(sources.items())[-12:]),
        )
        self.prune()


def collect_sources(data, sources):
    """Bind each identifier to its own record, excluding nested result lists."""

    def walk(node, depth):
        if depth > 4:
            return
        if isinstance(node, dict):
            fields = {
                k: str(v)[:1600]
                for k, v in node.items()
                if isinstance(v, (str, int, float)) and not str(k).endswith("_id")
            }
            for key in ("paper_id", "chunk_id", "evidence_id"):
                ref = node.get(key)
                if isinstance(ref, str) and 0 < len(ref.strip()) <= 256 and len(sources) < 64:
                    text = json.dumps(fields, ensure_ascii=False)[:2000]
                    if len(text) > len(sources.get(ref.strip(), "")):
                        sources[ref.strip()] = text
            for v in node.values():
                walk(v, depth + 1)
        elif isinstance(node, (list, tuple)):
            for v in node[:20]:
                walk(v, depth + 1)

    walk(data, 0)


def validate_report(text, sources):
    # Legacy prose can be surfaced only as unconfirmed, never as a verified claim.
    if not text.startswith(("{", "[", "`")) and text:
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
    if not report.conclusion or not refs or not refs.issubset(sources):
        raise ValueError("Missing or unknown evidence")
    for metric in report.metrics:
        pattern = r"(?<![\w.+-])" + re.escape(metric.value) + r"(?!\w|\.\d)"
        if not set(metric.evidence_refs).issubset(refs) or not all(
            re.search(pattern, sources[ref]) for ref in metric.evidence_refs
        ):
            raise ValueError("Unsupported metric")
    return {"report_status": "VALIDATED", "report": report.model_dump()}
