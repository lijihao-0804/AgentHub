#!/usr/bin/env python3
"""Offline E4 Wave 1 paired and evidence analysis; never calls a provider."""

from __future__ import annotations

import argparse
import json
import random
import sys
from collections import Counter, defaultdict
from pathlib import Path
from statistics import mean

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))

from benchmarks.experiments.e4_rag_e2e.formal_run import _selection  # noqa: E402

DEFAULT_SOURCE = ROOT / ".scratch/e4-formal-1214-20261217"
DEFAULT_OUTPUT = ROOT / "docs/reviews/evidence/exp-e4"
PAIRS = [("R3", "R1"), ("R3", "R2"), ("R4", "R3"), ("R4", "R1"), ("R2", "R1")]
PAIR_CLASS = {
    "R3-R1": "primary",
    "R3-R2": "exploratory",
    "R4-R3": "exploratory",
    "R4-R1": "exploratory",
    "R2-R1": "exploratory",
}


def read_rows(path: Path) -> list[dict]:
    return [
        json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()
    ]


def percentile(values: list[float], p: float) -> float:
    values = sorted(values)
    pos = (len(values) - 1) * p
    lo = int(pos)
    hi = min(lo + 1, len(values) - 1)
    return values[lo] + (values[hi] - values[lo]) * (pos - lo)


def bootstrap_ci(
    differences: dict[str, float], groups_by_query: dict[str, str], seed: int
) -> list[float] | None:
    groups: dict[str, list[float]] = defaultdict(list)
    for query_id, delta in differences.items():
        groups[groups_by_query[query_id]].append(delta)
    names = sorted(groups)
    if not names:
        return None
    rng = random.Random(seed)
    estimates = []
    for _ in range(10000):
        sampled = [names[rng.randrange(len(names))] for _ in names]
        estimates.append(mean(value for name in sampled for value in groups[name]))
    return [percentile(estimates, 0.025), percentile(estimates, 0.975)]


def paired(rows: list[dict], a: str, b: str, seed: int) -> dict:
    by = {(r["query_id"], r["arm"]): r for r in rows}
    keys = sorted(
        {
            q
            for q, arm in by
            if arm == a
            and (q, b) in by
            and by[q, a]["answer_f1"] is not None
            and by[q, b]["answer_f1"] is not None
        }
    )
    differences = {q: by[q, a]["answer_f1"] - by[q, b]["answer_f1"] for q in keys}
    clusters = {q: by[q, a]["group_id"] for q in keys}
    counts = Counter("win" if d > 0 else "loss" if d < 0 else "tie" for d in differences.values())
    if sum(counts.values()) != len(keys):
        raise ValueError(
            f"W/L/T denominator mismatch for {a}-{b}: {sum(counts.values())} != {len(keys)}"
        )
    comparison = f"{a}-{b}"
    result = {
        "comparison": comparison,
        "classification": PAIR_CLASS[comparison],
        "complete_pairs": len(keys),
        "source_groups": len(set(clusters.values())),
        "delta_f1": mean(differences.values()),
        "ci95": bootstrap_ci(differences, clusters, seed),
        "win_loss_tie": {k: counts[k] for k in ("win", "loss", "tie")},
    }
    result["by_hop"] = {}
    for hop in (2, 3, 4):
        sub = [q for q in keys if by[q, a]["hop"] == hop]
        hop_diffs = {q: differences[q] for q in sub}
        result["by_hop"][str(hop)] = {
            "complete_pairs": len(sub),
            "source_groups": len({clusters[q] for q in sub}),
            "delta_f1": mean(hop_diffs.values()) if sub else None,
            "ci95": bootstrap_ci(hop_diffs, clusters, seed + hop) if sub else None,
            "win_loss_tie": {
                k: sum(
                    (d > 0 if k == "win" else d < 0 if k == "loss" else d == 0)
                    for q in sub
                    for d in [differences[q]]
                )
                for k in ("win", "loss", "tie")
            },
        }
    return result


def analyze_scope(
    scope: str, rows: list[dict], ledger_path: Path, candidate_path: Path, seed: int
) -> dict:
    by = {(r["query_id"], r["arm"]): r for r in rows}
    ledger = read_rows(ledger_path)
    candidate_doc = json.loads(candidate_path.read_text(encoding="utf-8"))
    candidates = {r["query_id"]: r for r in candidate_doc["candidates"]}
    out = {"paired_comparisons": [paired(rows, a, b, seed + i) for i, (a, b) in enumerate(PAIRS)]}

    quadrants = {}
    for arm in ("R0", "R1", "R2", "R3", "R4"):
        cells = defaultdict(list)
        for row in rows:
            if row["arm"] == arm and row["answer_em"] is not None:
                cells[(bool(row["complete_evidence_coverage"]), bool(row["answer_em"]))].append(
                    row["answer_f1"]
                )
        quadrants[arm] = {
            f"complete_evidence={'yes' if ev else 'no'};em={'yes' if em else 'no'}": {
                "n": len(vals),
                "scored_n": sum(v is not None for v in vals),
                "mean_f1": mean(v for v in vals if v is not None)
                if any(v is not None for v in vals)
                else None,
            }
            for ev in (True, False)
            for em in (True, False)
            for vals in [cells[(ev, em)]]
        }
    out["evidence_x_correctness"] = quadrants
    out["bd_error_proportions"] = {}
    for arm, cells in quadrants.items():
        b_count = cells["complete_evidence=yes;em=no"]["n"]
        d_count = cells["complete_evidence=no;em=no"]["n"]
        denominator = b_count + d_count
        out["bd_error_proportions"][arm] = {
            "denominator_name": "scored EM failures (B + D)",
            "denominator_n": denominator,
            "B_complete_evidence_em_wrong": {
                "n": b_count,
                "proportion": b_count / denominator if denominator else None,
            },
            "D_incomplete_evidence_em_wrong": {
                "n": d_count,
                "proportion": d_count / denominator if denominator else None,
            },
        }

    categories = Counter()
    negative = Counter()
    r4_queries = sorted(q for q, arm in by if arm == "R4")
    for query_id in r4_queries:
        r4, r3, r1 = by[query_id, "R4"], by[query_id, "R3"], by[query_id, "R1"]
        if r3["answer_f1"] is None or r1["answer_f1"] is None:
            categories["unscorable_need_proxy"] += 1
        else:
            triggered = bool(r4["extra_llm"])
            need = r3["answer_f1"] > r1["answer_f1"]
            label = (
                "correct_trigger"
                if triggered and need
                else "missed_trigger"
                if need
                else "ineffective_trigger"
                if triggered
                else "correct_skip"
            )
            categories[label] += 1
        if (
            r4["answer_f1"] is not None
            and r1["answer_f1"] is not None
            and r4["answer_f1"] < r1["answer_f1"]
        ):
            negative["all_r4"] += 1
            if r4["extra_llm"]:
                negative["triggered"] += 1
                if r4["selector_valid"]:
                    negative["triggered_valid_receipt"] += 1

    receipt_by_key = {
        r.get("key"): r
        for r in ledger
        if r.get("event") == "settle" and r.get("key", "").endswith("/R4/selection")
    }
    receipt_stats = Counter()
    negative_evidence_state = Counter()
    system_delta_sum = 0.0
    for query_id in r4_queries:
        r4, r1 = by[query_id, "R4"], by[query_id, "R1"]
        if not r4["extra_llm"]:
            continue
        receipt_stats["triggered"] += 1
        receipt = receipt_by_key.get(f"{scope}/{query_id}/R4/selection")
        if receipt is None:
            receipt_stats["missing_settled_receipt"] += 1
            continue
        ranking = (
            candidates.get(query_id, {})
            .get("arms", {})
            .get("qwen3_rerank", {})
            .get("rerank_ranking", [])
        )
        valid = bool(r4["selector_valid"])
        selected, receipt_valid = _selection(receipt["content"], ranking)
        if receipt_valid != valid:
            raise ValueError(
                f"Saved selector_valid disagrees with formal_run._selection for {scope}/{query_id}"
            )
        baseline = ranking[:5]
        receipt_stats["settled_receipts"] += 1
        receipt_stats["valid_receipts"] += int(valid)
        receipt_stats["valid_selected_passages"] += len(selected) if valid else 0
        receipt_stats["valid_selections_differ_from_r1_top5"] += int(
            valid and [x.get("chunk_id") for x in selected] != [x.get("chunk_id") for x in baseline]
        )
        if valid:
            receipt_stats["valid_receipt_triggered_cases"] += 1
            receipt_stats["complete_evidence_gained"] += int(
                r4["complete_evidence_coverage"] > r1["complete_evidence_coverage"]
            )
            receipt_stats["complete_evidence_lost"] += int(
                r4["complete_evidence_coverage"] < r1["complete_evidence_coverage"]
            )
            if r4["answer_f1"] is not None and r1["answer_f1"] is not None:
                delta = r4["answer_f1"] - r1["answer_f1"]
                system_delta_sum += delta
                receipt_stats["system_f1_scored"] += 1
                receipt_stats["system_f1_win"] += int(delta > 0)
                receipt_stats["system_f1_loss"] += int(delta < 0)
                receipt_stats["system_f1_tie"] += int(delta == 0)
                if delta < 0:
                    r1_complete = bool(r1["complete_evidence_coverage"])
                    r4_complete = bool(r4["complete_evidence_coverage"])
                    evidence_state = (
                        "complete_evidence_lost"
                        if r1_complete and not r4_complete
                        else "complete_evidence_gained"
                        if not r1_complete and r4_complete
                        else "complete_evidence_retained"
                        if r1_complete and r4_complete
                        else "neither_complete"
                    )
                    negative_evidence_state[evidence_state] += 1

    out["r4_trigger_error"] = {
        "categories": dict(categories),
        "negative_vs_r1_count": dict(negative),
        "triggered_valid_receipt_losses_by_evidence_state": dict(negative_evidence_state),
        "definition": (
            "Observed trigger is R4.extra_llm; the offline need proxy is R3 F1 > R1 F1. "
            "Negative is R4 F1 < R1 F1; it is not by itself causal attribution."
        ),
        "receipt_vs_system": {
            "receipt_mechanism": (
                "formal_run._selection(receipt content, exact formal qwen3_rerank ranking); "
                "saved selector_valid is asserted equal to helper validity."
            ),
            "system_outcome": (
                "Observed R4-R1 answer F1 and complete-evidence deltas among triggered cases."
            ),
            "aggregate": {
                **dict(receipt_stats),
                "mean_system_delta_f1_valid_receipts": system_delta_sum
                / receipt_stats["system_f1_scored"]
                if receipt_stats["system_f1_scored"]
                else None,
            },
        },
    }

    qs = {q for q, arm in by if arm == "R2"}
    transitions = defaultdict(list)
    for query_id in sorted(qs):
        r1, r2 = by[query_id, "R1"], by[query_id, "R2"]
        e1, e2 = bool(r1["complete_evidence_coverage"]), bool(r2["complete_evidence_coverage"])
        transition = (
            "gained"
            if not e1 and e2
            else "lost"
            if e1 and not e2
            else "retained"
            if e1
            else "neither"
        )
        delta = (
            r2["answer_f1"] - r1["answer_f1"]
            if r1["answer_f1"] is not None and r2["answer_f1"] is not None
            else None
        )
        transitions[transition].append(delta)
    out["r2_mmr_diagnostic"] = {
        "transition_counts": {
            name: {
                "n": len(deltas),
                "f1_scored_n": sum(value is not None for value in deltas),
                "f1_win": sum(value is not None and value > 0 for value in deltas),
                "f1_loss": sum(value is not None and value < 0 for value in deltas),
                "f1_tie": sum(value == 0 for value in deltas),
                "mean_delta_f1": mean(value for value in deltas if value is not None)
                if any(value is not None for value in deltas)
                else None,
            }
            for name, deltas in transitions.items()
        },
        "paired_summary": next(
            item for item in out["paired_comparisons"] if item["comparison"] == "R2-R1"
        ),
    }

    unscored = Counter()
    for row in rows:
        if row["answer_em"] is None:
            status = next(
                (
                    entry.get("status")
                    for entry in ledger
                    if entry.get("key") == f"{scope}/{row['query_id']}/{row['arm']}/answer"
                    and entry.get("event") == "locked_no_retry"
                ),
                "unmatched_ledger_status",
            )
            unscored[f"{row['arm']}:{status}"] += 1
    out["unscored_provider_answers"] = dict(unscored)
    return out


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--source", type=Path, default=DEFAULT_SOURCE)
    ap.add_argument("--output", type=Path, default=DEFAULT_OUTPUT)
    ap.add_argument("--seed", type=int, default=20261217)
    args = ap.parse_args()
    candidate_root = (
        ROOT
        / "benchmarks/experiments/e4_rag_e2e/results/independent-confirmation-candidates-20261217"
    )
    data = {
        scope: analyze_scope(
            scope,
            read_rows(args.source / scope / "scores.jsonl"),
            args.source / scope / "ledger.jsonl",
            candidate_root / f"{scope}.json",
            args.seed + i * 100,
        )
        for i, scope in enumerate(("frozen-200", "independent-120"))
    }
    args.output.mkdir(parents=True, exist_ok=True)
    (args.output / "paired_all_arms.json").write_text(
        json.dumps(
            {
                "seed": args.seed,
                "bootstrap_replicates": 10000,
                "cluster": "group_id/source paragraph group",
                "scopes": data,
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    (args.output / "error_decomposition.json").write_text(
        json.dumps(
            {
                "scopes": {
                    k: {
                        "evidence_x_correctness": v["evidence_x_correctness"],
                        "bd_error_proportions": v["bd_error_proportions"],
                        "r4_trigger_error": v["r4_trigger_error"],
                        "r2_mmr_diagnostic": v["r2_mmr_diagnostic"],
                    }
                    for k, v in data.items()
                }
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    print(f"Wrote offline Wave 1 evidence to {args.output}")


if __name__ == "__main__":
    main()
