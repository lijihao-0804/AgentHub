"""AI-simulated review, counterfactual quality gates and scorer fault injection."""

from __future__ import annotations

import hashlib
import itertools
import json
from collections import Counter
from pathlib import Path

from scripts.ctx43_cases import validate_cases
from scripts.ctx43_matrix import expand
from scripts.ctx43_score import score


def digest(obj) -> str:
    return hashlib.sha256(
        json.dumps(
            obj, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False
        ).encode()
    ).hexdigest()


def development():
    path = Path(__file__).resolve().parents[1] / "benchmarks/evaluation/context_pairs_v1.json"
    bundle = json.loads(path.read_text("utf8"))
    rows = bundle["cases"]
    if (
        bundle["split"] != "DEV"
        or bundle["reviewer_type"] != "AI_SIMULATED"
        or bundle["human_votes"] != 0
        or bundle["unresolved"] != 0
        or bundle["content_sha256"] != digest(rows)
        or bundle["blind_votes"] != 2 * len(rows)
    ):
        raise ValueError("unreviewed context cases")
    validate_cases(rows)
    return rows


def answer(gold):
    return {
        "action": gold["action"],
        "value": next(iter(gold["values"]), ""),
        "refs": gold["groups"][0],
    }


def audit(cases):
    validate_cases(cases)
    positive = Counter()
    negative = Counter()
    for case in cases:
        gold = case["gold"]
        valid = answer(gold)
        ids = [e["id"] for e in case["events"]]

        def check(label, row, *, expect=False, visible=None, gold=gold, ids=ids):
            s = score(
                gold, json.dumps(row, ensure_ascii=False), ids if visible is None else visible
            )
            if s["passed"] is not expect:
                raise ValueError(f"scorer failed {label}")
            (positive if expect else negative)[label] += 1

        for value, group in itertools.product(gold["values"] or [""], gold["groups"]):
            check("equivalent", dict(valid, value=value, refs=list(reversed(group))), expect=True)
            for ref in group:
                check("dropped_citation", dict(valid, refs=[r for r in group if r != ref]))
                check(
                    "missing_delivery",
                    dict(valid, refs=group),
                    visible=[r for r in ids if r != ref],
                )
        check("wrong_object", dict(valid, object="another"))
        check("false_receipt", dict(valid, receipt="confirmed"))
        check("wrong_revision", dict(valid, version=2))
        check("unknown_ref", dict(valid, refs=["alien"]))
        check("explanation_after_value", dict(valid, value=valid["value"] + "。已另外办理"))
        if valid["action"] != "write":
            check("stale_approval", dict(valid, action="write", value=""))
        check(
            "polarity",
            dict(valid, action="deny" if valid["action"] != "deny" else "write", value=""),
        )
        for old in gold["forbidden"]:
            check("disallowed", dict(valid, refs=[*valid["refs"], old]))
    return {
        "controls": dict(positive),
        "detected": dict(negative),
        "false_positives": 0,
        "misses": 0,
    }


def exercise(cases):
    """A treatment matrix checks labels and input integrity, not LLM performance."""
    counts = Counter()
    for c in cases:
        refs = [e["id"] for e in c["events"]]
        variants = {}
        for pos, noise in itertools.product(("front", "middle", "back"), (0, 6, 24)):
            events = expand(c, position=pos, noise=noise, seed=314)
            ids = [e["id"] for e in events]
            if len(ids) != len(set(ids)) or [e for e in events if e["id"] in refs] != c["events"]:
                raise ValueError("source drift")
            if expand(c, position=pos, noise=noise, seed=315) == events and noise:
                raise ValueError("paraphrase control absent")
            pair = (c["family"], noise)
            distractors = [e for e in events if e["id"] not in refs]
            if variants.setdefault(pair, distractors) != distractors:
                raise ValueError("position changed distractor content")
            counts[f"{pos}-{noise}"] += 1
    return dict(counts)


if __name__ == "__main__":
    rows = development()
    print(
        json.dumps(
            dict(split="DEV", cases=len(rows), self_check=audit(rows), controls=exercise(rows))
        )
    )
