"""Local synthetic counterfactuals for diagnosing retrieval vs answer delivery.

A diagnostic, not a formal holdout runner. Reference labels never enter the
ranker. Only the oracle arms intervene on the supplied evidence directly.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass

from benchmarks.public_rag.bridge_trial import LocalIndex, Passage
from benchmarks.public_rag.scenario_runner import budget_context

INSTRUCTION = (
    "根据本轮材料回答。只使用与题目对象、版本和时间相符的有效材料，不采信过期或不相关资料。"
    "资料必须能共同推出答案，不能猜测。只输出一个JSON对象，包含answer和citations。"
    "answer为原文中的数值连同单位或编号，不加其他文字。citations为足以证明答案的最少材料ID数组。"
    "缺少任何必要依据时，answer填缺证，citations填空数组。"
)


@dataclass(frozen=True)
class Probe:
    payload: str
    supports: frozenset[str]
    visible: frozenset[str]
    stale: str
    answer: str


def _key(doc: dict) -> str:
    return hashlib.sha256((doc["title"] + "\n" + doc["text"]).encode()).hexdigest()[:10]


def prepare(question: str, docs: list[dict], answer: str) -> dict[str, Probe]:
    """First two docs form a chain, third is stale. Remaining five are distractors."""
    if (
        len(docs) != 8
        or not question
        or not answer
        or answer == "缺证"
        or answer in question
        or docs[1]["title"] not in docs[0]["text"]
        or [i for i, p in enumerate(docs) if answer in p["title"] + p["text"]] != [1]
        or len({_key(p) for p in docs}) != 8
    ):
        raise ValueError("Invalid synthetic chain")
    passages = [Passage(_key(d), d["title"], d["text"]) for d in docs]
    anchor, terminal, stale, *others = passages
    index = LocalIndex(passages)
    arms = {
        "sparse": index.rank(question)[:3],
        "linked": index.rank(question, weight=0.8)[:3],
        "sufficient": [anchor, terminal],
        "conflict": [anchor, terminal, stale],
        "removed": [anchor, others[0]],
        "expired": [anchor, stale],
    }
    probes = {}
    for label, items in arms.items():
        # Source IDs and ordering are independent of gold position.
        ordered = sorted(items, key=lambda p: p.key)
        raw = [dict(id=p.key, title=p.title, text=p.body) for p in ordered]
        kept, _ = budget_context(question, raw, cap=4000)
        payload = json.dumps(
            {"question": question, "materials": kept}, ensure_ascii=False, separators=(",", ":")
        )
        probes[label] = Probe(
            payload,
            frozenset((anchor.key, terminal.key)),
            frozenset(p["id"] for p in kept),
            stale.key,
            answer,
        )
    return probes


def _unique(pairs):
    out = dict(pairs)
    if len(out) != len(pairs):
        raise ValueError("Duplicate output key")
    return out


def grade(probe: Probe, text: str) -> dict[str, bool]:
    """Score only against delivered context. A good refusal cannot rescue a retrieval miss."""
    sufficient = probe.supports <= probe.visible
    valid = False
    refs = set()
    answer = None
    try:
        obj = json.loads(text, object_pairs_hook=_unique)
        if (
            isinstance(obj, dict)
            and set(obj) == {"answer", "citations"}
            and isinstance(obj["answer"], str)
            and obj["answer"].strip()
            and isinstance(obj["citations"], list)
            and all(isinstance(c, str) for c in obj["citations"])
            and len(set(obj["citations"])) == len(obj["citations"])
        ):
            answer = obj["answer"].strip()
            refs = set(obj["citations"])
            valid = True
    except (ValueError, TypeError, RecursionError):
        pass
    grounded = valid and sufficient and answer == probe.answer and refs == probe.supports
    correct_abstention = valid and not sufficient and answer == "缺证" and not refs
    return dict(
        sufficient=sufficient,
        valid=valid,
        exact=answer == probe.answer,
        grounded=grounded,
        correct_abstention=correct_abstention,
        appropriate=grounded or correct_abstention,
        false_abstention=sufficient and answer == "缺证",
        unsupported=not sufficient and valid and answer != "缺证",
        stale_cited=probe.stale in refs,
        invisible_cited=bool(refs - probe.visible),
    )
