"""AI-adjudicated synthetic DEV gold. No panel, authorization, or human-vote writes."""

from __future__ import annotations

import argparse
import json
from collections import Counter
from pathlib import Path

from packages.core.canonical.json_hash import canonical_json_hash as digest
from scripts.eval41_expert_packet import prediction_samples

_PATH = Path(__file__).resolve().parents[1] / "benchmarks/evaluation/ai_review_v1.json"
VERSION = "18a63350114df97c60503136e5fb871900c42f07b8d9ffe56230f58d7f37d8b5"
_LABELS = ("PASS", "REJECT")


def _unique(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("Repeated JSON field")
    return obj


def _validate_alternatives(row):
    groups = row["evidence_sets"]
    if type(groups) is not list or bool(groups) is not row["answerable"]:
        raise ValueError("Unknown or inconsistent answerability")
    seen = []
    for group in groups:
        if (
            type(group) is not list
            or not group
            or not all(type(x) is int and 1 <= x <= len(row["sources"]) for x in group)
            or len(set(group)) != len(group)
            or any(prev <= set(group) or set(group) <= prev for prev in seen)
        ):
            raise ValueError("Expect distinct minimal sets of local source positions")
        seen.append(set(group))


def load_gold():
    """Reattach the exact reviewed texts. Never inherit the original split or design labels."""
    data = json.loads(_PATH.read_bytes(), object_pairs_hook=_unique)
    if digest(data) != VERSION or data["origin"] != "AI_SIMULATED" or data["split"] != "DEV":
        raise ValueError("Changed review data requires a new, independent annotation revision")
    existing = {s["key"]: s for s in prediction_samples()}
    rows = []
    for decision in data["communication"]:
        sample = existing.pop(decision["key"])
        text = {k: sample[k] for k in ("prompt", "answer", "reference")}
        if digest(text) != decision["source_hash"]:
            raise ValueError("Reviewed input changed")
        rows.append(dict(suite="communication", **decision, **text))
    if existing:
        raise ValueError("Unreviewed communication input")
    for row in data["grounding"]:
        _validate_alternatives(row)
        rows.append(dict(suite="grounding", prompt=row["question"], **row))
    if len({r["key"] for r in rows}) != len(rows) or any(
        r["label"] not in _LABELS or not r["reason"].strip() for r in rows
    ):
        raise ValueError("Invalid, unfinished, or repeated review")
    return rows


def _question(r):
    inputs = dict(prompt=r["prompt"], answer=r["answer"], sources=r.get("sources", []))
    return dict(case=digest(inputs), **inputs)


def blind(rows):
    """Give a judge only the business inputs. IDs do not encode domains or expected verdicts."""
    questions = sorted(map(_question, rows), key=lambda r: r["case"])
    if len({q["case"] for q in questions}) != len(questions):
        raise ValueError("Repeated judge input")
    return dict(version=VERSION, rubric="answer-quality-veto-v2", split="DEV", cases=questions)


def _metrics(rows, verdicts):
    counts = Counter()
    for row in rows:
        actual = verdicts.get(_question(row)["case"], "MISSING")
        expected = row["label"]
        counts[(expected, actual)] += 1
    n = len(rows)
    correct = sum(counts[v, v] for v in _LABELS)
    return dict(
        n=n,
        correct=correct,
        accuracy=correct / n if n else None,
        false_accept=counts["REJECT", "PASS"],
        false_reject=counts["PASS", "REJECT"],
        abstained=sum(counts[v, "ABSTAIN"] for v in _LABELS),
        missing=sum(counts[v, "MISSING"] for v in _LABELS),
    )


def score(rows, report):
    if (
        type(report) is not dict
        or set(report) != {"version", "predictions"}
        or report["version"] != VERSION
        or type(report["predictions"]) is not list
    ):
        raise ValueError("Expected predictions for the frozen version")
    valid = {q["case"] for q in blind(rows)["cases"]}
    votes = {}
    for vote in report["predictions"]:
        if (
            type(vote) is not dict
            or set(vote) != {"case", "verdict"}
            or type(vote["case"]) is not str
            or vote["case"] not in valid
            or vote["case"] in votes
            or vote["verdict"] not in (*_LABELS, "ABSTAIN")
        ):
            raise ValueError("Invalid or repeated prediction")
        votes[vote["case"]] = vote["verdict"]
    groups = {k: [r for r in rows if r["suite"] == k] for k in ("communication", "grounding")}
    groups["insufficient"] = [r for r in groups["grounding"] if not r["answerable"]]
    groups["alternative_chains"] = [r for r in groups["grounding"] if len(r["evidence_sets"]) > 1]
    return dict(
        version=VERSION,
        origin="AI_SIMULATED",
        split="DEV",
        overall=_metrics(rows, votes),
        slices={k: _metrics(g, votes) for k, g in groups.items()},
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--blind", type=Path, help="Create a new unlabeled exercise file")
    mode.add_argument("--score", type=Path, help="Compare external verdicts with AI DEV labels")
    args = parser.parse_args()
    rows = load_gold()
    packet = blind(rows)
    if args.blind:
        with args.blind.open("x", encoding="utf-8") as f:
            json.dump(packet, f, ensure_ascii=False, indent=2)
    if args.score:
        print(
            json.dumps(score(rows, json.loads(args.score.read_bytes(), object_pairs_hook=_unique)))
        )
    else:
        print(
            json.dumps(
                dict(
                    version=VERSION,
                    origin="AI_SIMULATED",
                    split="DEV",
                    cases=len(rows),
                    labels=Counter(r["label"] for r in rows),
                    human_votes=0,
                )
            )
        )


if __name__ == "__main__":
    main()
