"""Offline, paired support retrieval audit on official MuSiQue-Ans v1.0 dev."""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import math
import unicodedata
from collections import Counter
from pathlib import Path
from statistics import fmean
from time import perf_counter_ns
from unittest.mock import patch

from benchmarks.public_rag.scenario_metrics import evidence_metrics, paired_group_ci

DEV_SHA256 = "15fa63794d18a94ce12411aca6e2327e65b6e83b0b1490efab3f1962e48abf3b"
COHORT_SHA256 = "73393f69f197190e6373968cb91f918a427fd53f65c256c3f4a0c4a4d93bbea8"
CAP, LIMIT = 4000, 4
ARMS = (("bm25", 0.0), ("bridge", 0.8))


def _bridge():
    # bridge_trial -> scenario_runner imports the legacy worker at module load.
    # Disable its dotenv source during the standalone CLI import. No worker is started.
    from packages.core.config.settings import Settings

    with patch.dict(Settings.model_config, env_file=None):
        from benchmarks.public_rag import bridge_trial

    return bridge_trial


def _groups(rows: list[dict]) -> list[int]:
    """Connect equal normalized questions or supporting bodies across the entire dev file."""
    parents = list(range(len(rows)))

    def root(i):
        while parents[i] != i:
            parents[i] = parents[parents[i]]
            i = parents[i]
        return i

    first = {}
    for i, row in enumerate(rows):
        texts = [("q", row["question"])]
        texts.extend(("p", p["paragraph_text"]) for p in row["paragraphs"] if p["is_supporting"])
        for kind, text in texts:
            normalized = " ".join(unicodedata.normalize("NFKC", text).casefold().split())
            a, b = root(i), root(first.setdefault((kind, normalized), i))
            parents[max(a, b)] = min(a, b)
    return [root(i) for i in range(len(rows))]


def _size(records):
    return len(json.dumps(records, ensure_ascii=False, separators=(",", ":")).encode())


def _score(question, pool, gold, budget_context):
    # Mirror bridge_trial's wire aliases. Reference markers never enter these records.
    records = [{"id": f"P{i:02d}", "title": p.title, "body": p.body} for i, p in enumerate(pool)]
    kept, meta = budget_context(question, records, CAP)
    # Independently serialize the entire list on each try, including JSON delimiters.
    expected = []
    for record in records:
        if _size([*expected, record]) <= CAP:
            expected.append(record)
    if kept != expected or meta["status"] != "ADMITTED" or meta["evidence_bytes"] != _size(kept):
        raise ValueError("Evidence budget mismatch")
    keys = {rec["id"]: p.key for rec, p in zip(records, pool, strict=True)}
    predicted = {keys[x["id"]] for x in kept}
    project = evidence_metrics([list(gold)], list(predicted))
    # MuSiQue SupportMetric uses set precision/recall. Check against direct counts.
    hits = len(gold & predicted)
    f1 = 2 * hits / (len(predicted) + len(gold))
    precision, recall = project["evidence_precision"], project["best_evidence_recall"]
    harmonic = 2 * precision * recall / (precision + recall) if precision + recall else 0
    complete = int(gold <= predicted)
    if (
        not math.isclose(f1, harmonic, abs_tol=1e-12)
        or complete != project["complete_evidence_set"]
    ):
        raise ValueError("Support score mismatch")
    return {
        "pre_complete": int(gold <= set(keys.values())),
        "complete": complete,
        "support_em": int(gold == predicted),
        "support_f1": f1,
        "precision": precision,
        "recall": recall,
        "bytes": _size(kept),
    }


def _evaluate(row, position, bridge):
    paragraphs = row["paragraphs"]
    hops = len(row["question_decomposition"])
    if row["answerable"] is not True or hops not in (2, 3, 4) or not 17 <= len(paragraphs) <= 20:
        raise ValueError("Invalid MuSiQue-Ans case")
    if any(type(p["idx"]) is not int or type(p["is_supporting"]) is not bool for p in paragraphs):
        raise ValueError("Invalid paragraph annotation")
    gold = {str(p["idx"]) for p in paragraphs if p["is_supporting"]}
    if not gold:
        raise ValueError("Missing support")
    index = bridge.LocalIndex(
        [bridge.Passage(str(p["idx"]), p["title"], p["paragraph_text"]) for p in paragraphs]
    )
    arms = {}
    for name, weight in ARMS if position % 2 == 0 else reversed(ARMS):
        start = perf_counter_ns()
        ranked = index.rank(row["question"], weight=weight)
        elapsed = perf_counter_ns() - start
        arms[name] = _score(row["question"], ranked[:LIMIT], gold, bridge.budget_context)
        arms[name]["rank_us"] = elapsed / 1000
    return {"query_id": position, "hops": hops, "pool": len(paragraphs), "arms": arms}


def _summarize(rows):
    deltas = Counter(r["arms"]["bridge"]["complete"] - r["arms"]["bm25"]["complete"] for r in rows)
    report = {
        "n": len(rows),
        "pool_sizes": {str(k): v for k, v in sorted(Counter(r["pool"] for r in rows).items())},
        "paired_complete": {"wins": deltas[1], "losses": deltas[-1], "ties": deltas[0]},
    }
    for name, _ in ARMS:
        scores = [row["arms"][name] for row in rows]
        times = sorted(v["rank_us"] for v in scores)
        report[name] = {
            **{k: sum(v[k] for v in scores) for k in ("pre_complete", "complete", "support_em")},
            **{
                k: round(fmean(v[k] for v in scores), 9)
                for k in ("support_f1", "precision", "recall", "bytes")
            },
            "max_bytes": max(v["bytes"] for v in scores),
            "rank_us": {
                "mean": round(fmean(times), 3),
                "p50": times[math.ceil(0.5 * len(times)) - 1],
                "p95": times[math.ceil(0.95 * len(times)) - 1],
            },
        }
    return report


def run(path: Path) -> dict:
    raw = path.read_bytes()
    if hashlib.sha256(raw).hexdigest() != DEV_SHA256:
        raise ValueError("Expected unmodified official MuSiQue-Ans v1.0 dev JSONL")
    rows = [json.loads(line) for line in raw.splitlines()]
    if len(rows) != 2417 or len({r["id"] for r in rows}) != len(rows):
        raise ValueError("Missing or duplicate dev cases")
    cohort = Path(__file__).with_name("bridge_cohort.csv").read_text(encoding="ascii")
    if hashlib.sha256(cohort.encode()).hexdigest() != COHORT_SHA256:
        raise ValueError("Bridge cohort changed")
    frozen = [int(r["row"]) for r in csv.DictReader(cohort.splitlines()) if r["split"] == "test"]
    groups = _groups(rows)
    bridge = _bridge()
    paired = [dict(_evaluate(r, i, bridge), group_id=groups[i]) for i, r in enumerate(rows)]
    ci = paired_group_ci(paired, "complete", "bm25", "bridge", samples=5000, seed=20261023)
    return {
        "dataset": "MuSiQue-Ans v1.0 dev",
        "dev_sha256": DEV_SHA256,
        "bridge_cohort_sha256": COHORT_SHA256,
        "policy": {"slots": LIMIT, "utf8_cap": CAP, "weights": dict(ARMS)},
        "all": _summarize(paired),
        "by_hops": {str(h): _summarize([r for r in paired if r["hops"] == h]) for h in (2, 3, 4)},
        "bridge_200": _summarize([paired[i] for i in frozen]),
        "paired_complete_bootstrap": {
            "groups": ci["groups"],
            "samples": 5000,
            "seed": 20261023,
            "delta": round(ci["difference"], 9),
            "ci95": [round(ci[k], 9) for k in ("ci_low", "ci_high")],
        },
    }


def _quality(report):
    """All deterministic fields must agree, regardless of machine speed."""
    if isinstance(report, dict):
        return {k: _quality(v) for k, v in report.items() if k != "rank_us"}
    return report


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("dev", type=Path, help="Official musique_ans_v1.0_dev.jsonl")
    parser.add_argument("--check", type=Path, help="Require matching aggregate except rank timings")
    parser.add_argument("--output", type=Path, help="Write a new JSON file instead of stdout")
    args = parser.parse_args()
    report = run(args.dev)
    if args.check and _quality(report) != _quality(json.loads(args.check.read_bytes())):
        parser.error("Deterministic results differ from reference")
    payload = json.dumps(report, indent=2, allow_nan=False)
    if args.output:
        with args.output.open("x", encoding="utf-8", newline="\n") as stream:
            print(payload, file=stream)
    else:
        print(payload)


if __name__ == "__main__":
    main()
