"""Offline diagnostics for one condition at a time. No model clients or dataset access."""

from __future__ import annotations

import json
import re
from collections.abc import Iterable
from statistics import fmean

from benchmarks.public_rag.experimental.attributed_reader import validate_reader_answer
from benchmarks.public_rag.night_reader import score_response


def concise_span(text: str) -> str:
    """Exploratory ablation only. A final parenthesis can also carry necessary information."""
    return re.sub(r"\s+\([^()]+\)[.!]?$", "", text).strip()


def score_span_ablation(row: dict, visible: dict[str, str], reply: str) -> dict:
    """Rescore the same strict reply. Never repair invalid JSON, citations or abstentions."""
    scores = score_response(row, visible, reply)
    if not scores["valid"] or scores["abstained"]:
        return scores
    parsed = validate_reader_answer(reply, [{"chunk_id": k} for k in visible])
    parsed["answer"] = concise_span(parsed["answer"])
    return score_response(row, visible, json.dumps(parsed, ensure_ascii=False))


def _summary(items: list[dict]) -> dict:
    def average(field: str, subset: list[dict]) -> float | None:
        return fmean(r[field] for r in subset) if subset else None

    full = [r for r in items if r["complete"]]
    missing = [r for r in items if not r["complete"]]
    return {
        "n": len(items),
        "n_complete": len(full),
        "n_incomplete": len(missing),
        **{
            field: average(field, items)
            for field in (
                "valid",
                "abstained",
                "answer_f1",
                "answer_em",
                "complete",
                "support_f1",
                "citation_precision",
                "citation_recall",
                "citation_f1",
                "citation_em",
                "joint",
            )
        },
        "f1_given_complete": average("answer_f1", full),
        "em_given_complete": average("answer_em", full),
        "f1_given_incomplete": average("answer_f1", missing),
        "em_given_incomplete": average("answer_em", missing),
        "assertion_given_incomplete": average("answered_incomplete", missing),
        "wrong_assertion_given_incomplete": average("wrong_assertion_incomplete", missing),
        "invalid_given_complete": sum(not r["valid"] for r in full),
        "abstentions_given_complete": sum(r["abstained"] for r in full),
        "wrong_assertions_given_complete": sum(
            r["valid"] and not r["abstained"] and not r["answer_em"] for r in full
        ),
    }


def by_hop(records: Iterable[tuple[int, dict]]) -> dict:
    """Pass (hop count, score_response result) pairs for a single arm/replicate."""
    groups: dict[str, list[dict]] = {"all": [], "2": [], "3": [], "4": []}
    for hops, scores in records:
        if type(hops) is not int or hops not in (2, 3, 4):
            raise ValueError("expected MuSiQue hop count")
        groups["all"].append(scores)
        groups[str(hops)].append(scores)
    return {key: _summary(items) for key, items in groups.items()}
