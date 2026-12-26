"""Matched, question-local sparse retrieval with optional title-link propagation.

Only the already authorized corpus for ONE case can be supplied. The scoring side
receives reference labels separately. No model, external index or persistent cache.
"""

from __future__ import annotations

import hashlib
import re
import unicodedata
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass
from statistics import fmean
from time import perf_counter_ns

from benchmarks.public_rag.candidate_recall_methods import WordBM25
from benchmarks.public_rag.scenario_metrics import evidence_metrics, paired_group_ci
from benchmarks.public_rag.scenario_runner import budget_context

_HAN = re.compile(r"[\u3400-\u9fff]{2,}")
_WORD = re.compile(r"[^\W_]+")


@dataclass(frozen=True)
class Passage:
    key: str
    title: str
    body: str


def _norm(text: str) -> str:
    return " ".join(_WORD.findall(unicodedata.normalize("NFKC", text).casefold()))


def _terms(text: str) -> str:
    def pairs(match):
        word = match[0]
        return " " + " ".join(word[i : i + 2] for i in range(len(word) - 1)) + " "

    return _HAN.sub(pairs, _norm(text))


def _mentions(title: str, text: str) -> bool:
    if not title or len(title) < 4 or title.isnumeric():
        return False
    if _HAN.search(title):
        return title in text
    return f" {title} " in f" {text} "


class LocalIndex:
    """No gold, hop count, split IDs or decomposition enter the ranker."""

    def __init__(self, passages: Sequence[Passage]):
        if not 1 <= len(passages) <= 64 or len({p.key for p in passages}) != len(passages):
            raise ValueError("Require a bounded, unique candidate set")
        self.lookup = {p.key: p for p in passages}
        # Tie-break on content, never the source ordinal or question ID.
        self.keys = sorted(
            self.lookup,
            key=lambda x: hashlib.sha256(
                (self.lookup[x].title + "\n" + self.lookup[x].body).encode()
            ).digest(),
        )
        self.index = WordBM25(
            {
                str(i): (str(i), _terms(self.lookup[k].title + " " + self.lookup[k].body))
                for i, k in enumerate(self.keys)
            }
        )

    def rank(self, question: str, *, weight: float = 0.0) -> list[Passage]:
        if not 0 <= weight <= 1:
            raise ValueError("Invalid bridge weight")
        hits = self.index.query(_terms(question), limit=len(self.keys))
        if not hits:
            return []
        scores = {self.keys[int(h["chunk_id"])]: h["score"] for h in hits}
        if weight:
            body = {k: _norm(p.body) for k, p in self.lookup.items()}
            titles = {k: _norm(p.title) for k, p in self.lookup.items()}
            # One bounded step. Multiple mentions in boilerplate do not multiply a vote.
            bonus = defaultdict(float)
            for k in list(scores)[:3]:
                for other in self.keys:
                    if other == k or titles[k] == titles[other]:
                        continue
                    if _mentions(titles[other], body[k]) or _mentions(titles[k], body[other]):
                        bonus[other] = max(bonus[other], weight * scores[k])
            for k, v in bonus.items():
                scores[k] = scores.get(k, 0.0) + v
        return [
            self.lookup[k]
            for k in sorted(self.keys, key=lambda k: -scores.get(k, 0))
            if scores.get(k, 0) > 0
        ]


def evaluate_one(
    question: str,
    passages: Sequence[Passage],
    evidence_sets: list[list[str]],
    *,
    weights: dict[str, float],
    cap: int,
    limit: int,
) -> dict:
    index = LocalIndex(passages)
    if not evidence_sets or any(not g or not set(g) <= index.lookup.keys() for g in evidence_sets):
        raise ValueError("Unknown or missing support reference")
    arms = {}
    for name, weight in weights.items():
        start = perf_counter_ns()
        ranked = index.rank(question, weight=weight)
        elapsed = perf_counter_ns() - start
        pool = ranked[:limit]
        # Opaque, fixed-width aliases keep body budgets independent of dataset IDs.
        records = [
            {"id": f"P{i:02d}", "title": p.title, "body": p.body} for i, p in enumerate(pool)
        ]
        kept, receipt = budget_context(question, records, cap)
        aliases = {v["id"]: p.key for v, p in zip(records, pool, strict=True)}
        visible = [aliases[d["id"]] for d in kept]
        scored = evidence_metrics(evidence_sets, visible)
        pre = evidence_metrics(evidence_sets, [p.key for p in pool])
        arms[name] = dict(
            **scored,
            pre_complete=pre["complete_evidence_set"],
            delivered=len(visible),
            bytes=receipt["evidence_bytes"],
            rank_us=elapsed / 1000,
            budget_loss=pre["complete_evidence_set"] - scored["complete_evidence_set"],
        )
    return arms


def summarize(rows: list[dict], baseline: str, candidate: str) -> dict:
    metric = "complete_evidence_set"
    estimate = paired_group_ci(rows, metric, baseline, candidate)
    out = {"paired": estimate}
    for arm in (baseline, candidate):
        vals = [r["arms"][arm] for r in rows]
        out[arm] = {
            "n": len(vals),
            "complete": sum(v[metric] for v in vals),
            "lost_to_budget": sum(v["budget_loss"] for v in vals),
            **{
                key: fmean(v[key] for v in vals)
                for key in (
                    "best_evidence_recall",
                    "evidence_precision",
                    "bytes",
                    "rank_us",
                    "delivered",
                )
            },
        }
    return out
