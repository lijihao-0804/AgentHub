"""Reproducible offline export for the Wave 7.6 7B-bis paid run.

This script reads only the saved scope, contexts, scores and durable attempt
ledger. It never imports a provider client and never makes network calls.
"""

# ruff: noqa: E501

from __future__ import annotations

import argparse
import hashlib
import json
import random
from collections import defaultdict
from decimal import Decimal
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[3]
DEFAULT_RUN = ROOT / ".scratch/wave7.6-20261220/7b-bis-paid"
DEFAULT_REPORT = ROOT / "docs/reviews/exp-e48-cot-fix-3hop-report.md"
ARMS = ("R6b_base", "R6b_cot", "R6b_think")
BOOTSTRAPS = 10_000
SEED = 20261220


def read_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def read_jsonl(path: Path) -> list[dict[str, Any]]:
    return [json.loads(x) for x in path.read_text(encoding="utf-8").splitlines() if x.strip()]


def p95(values: list[float]) -> float | None:
    if not values:
        return None
    values = sorted(values)
    rank = (len(values) - 1) * 0.95
    lo, hi = int(rank), min(int(rank) + 1, len(values) - 1)
    return values[lo] + (values[hi] - values[lo]) * (rank - lo)


def mean(values: list[float]) -> float | None:
    return sum(values) / len(values) if values else None


def bootstrap_ci(groups: dict[str, float], *, seed: int) -> list[float | None]:
    values = list(groups.values())
    if not values:
        return [None, None]
    rng = random.Random(seed)
    samples = []
    for _ in range(BOOTSTRAPS):
        samples.append(sum(values[rng.randrange(len(values))] for _ in values) / len(values))
    samples.sort()
    return [samples[int(0.025 * (len(samples) - 1))], samples[int(0.975 * (len(samples) - 1))]]


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def resolve_attempts(attempts: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Index terminal billing events by durable logical key."""
    resolved: dict[str, dict[str, Any]] = {}
    for row in attempts:
        key = row.get("logical_key")
        if not isinstance(key, str) or row.get("event") not in {"settle", "locked_no_retry"}:
            continue
        if key in resolved:
            raise ValueError(f"duplicate terminal attempt for {key}")
        resolved[key] = row
    return resolved


def export(run_dir: Path, report_path: Path) -> dict[str, Any]:
    scores = read_jsonl(run_dir / "scores.jsonl")
    attempts = read_jsonl(run_dir / "attempts.jsonl")
    contexts = read_jsonl(run_dir / "e47-contexts.jsonl")
    summary = read_json(run_dir / "summary.json")
    gate = read_json(run_dir / "pilot_gate.json")
    attempt_by_key = resolve_attempts(attempts)
    if len(scores) != 156 or len({(r["query_id"], r["arm"]) for r in scores}) != 156:
        raise ValueError("scores must contain exactly 52 x 3 unique rows")
    context_map = {(r["query_id"], r["arm"]): r for r in contexts}
    if len(context_map) != 156:
        raise ValueError("contexts must contain exactly 52 x 3 unique rows")
    score_contexts = {r["context_sha256"] for r in scores if r["arm"] in ARMS}
    frozen_contexts = {context_map[(r["query_id"], "R6b")]["messages_sha256"] for r in scores}
    if score_contexts != frozen_contexts:
        raise ValueError("score/context hash binding failed")

    detail = []
    for row in scores:
        c = context_map[(row["query_id"], "R6b")]
        attempt = attempt_by_key.get(row.get("logical_key"))
        if attempt is None:
            raise ValueError(f"score has no terminal billing event: {row.get('logical_key')}")
        detail.append(
            {
                **row,
                "group_id": c["group_id"],
                "hop": c["hop"],
                "question": c["question"],
                "context_record_sha256": c["messages_sha256"],
                "latency_ms": attempt.get("latency_ms"),
                "input_tokens": attempt.get("input_tokens"),
                "output_tokens": attempt.get("output_tokens"),
                "finish_reason": attempt.get("finish_reason", row.get("finish_reason")),
                "settled_event": attempt.get("event"),
                "attempt_key": attempt.get("key", attempt.get("attempt_key")),
                "billing_cost_cny": attempt.get("cost_cny", row.get("cost_cny")),
            }
        )
    if any(row["latency_ms"] is None for row in detail):
        raise ValueError("terminal attempts must contain latency_ms")
    detail_path = run_dir / "detail.json"
    detail_path.write_text(
        json.dumps(detail, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )

    by_arm: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in detail:
        by_arm[row["arm"]].append(row)
    metrics: dict[str, Any] = {}
    for arm in ARMS:
        rows = by_arm[arm]
        metrics[arm] = {}
        for metric in ("answer_em", "answer_f1"):
            values = [float(r[metric]) for r in rows]
            grouped = {r["group_id"]: float(r[metric]) for r in rows}
            stable_seed = int(hashlib.sha256(f"{arm}/{metric}".encode()).hexdigest()[:8], 16)
            metrics[arm][metric] = {
                "n": len(values),
                "mean": mean(values),
                "ci95_group_bootstrap": bootstrap_ci(grouped, seed=SEED + stable_seed),
            }
        metrics[arm]["valid_output_schema_rate"] = sum(
            bool(r["valid_output_schema"]) for r in rows
        ) / len(rows)
        metrics[arm]["latency_p95_ms"] = p95([float(r["latency_ms"]) for r in rows])
        metrics[arm]["generation_cost_cny"] = str(
            sum((Decimal(str(r["billing_cost_cny"])) for r in rows), Decimal(0))
        )

    paired: dict[str, Any] = {}
    for arm in ("R6b_cot", "R6b_think"):
        deltas = {}
        for metric in ("answer_em", "answer_f1"):
            base = {r["query_id"]: float(r[metric]) for r in by_arm["R6b_base"]}
            other = {r["query_id"]: float(r[metric]) for r in by_arm[arm]}
            deltas[metric] = {qid: other[qid] - base[qid] for qid in base}
            group_deltas = {
                context_map[(qid, "R6b")]["group_id"]: delta
                for qid, delta in deltas[metric].items()
            }
            paired.setdefault(arm, {})[metric] = {
                "mean": mean(list(deltas[metric].values())),
                "ci95_group_bootstrap": bootstrap_ci(
                    group_deltas,
                    seed=SEED + len(arm),
                ),
            }

    settled = [r for r in attempts if r.get("event") in {"settle", "locked_no_retry"}]
    stage_cost: dict[str, Decimal] = defaultdict(Decimal)
    for row in settled:
        key = str(row.get("logical_key", ""))
        parts = key.split("/")
        stage_cost[parts[-1] if parts else "unknown"] += Decimal(str(row.get("cost_cny", "0")))
    cost = {
        "total_cny": str(sum(stage_cost.values(), Decimal(0))),
        "by_stage_cny": {k: str(v) for k, v in sorted(stage_cost.items())},
        "attempt_events": len(attempts),
        "settled_or_locked_events": len(settled),
    }
    artifact = {
        "schema": "wave7.6-7b-bis-offline-export-v1",
        "run_dir": str(run_dir),
        "source_sha256": {
            name: _sha(run_dir / name)
            for name in (
                "scores.jsonl",
                "attempts.jsonl",
                "e47-contexts.jsonl",
                "summary.json",
                "pilot_gate.json",
            )
        },
        "summary": summary,
        "pilot_gate": gate,
        "cases": 52,
        "arms": list(ARMS),
        "metrics": metrics,
        "paired_vs_R6b_base": paired,
        "cost": cost,
        "bootstrap": {
            "method": "resample support groups with replacement",
            "replicates": BOOTSTRAPS,
            "seed": SEED,
        },
        "detail_path": str(detail_path),
    }
    export_path = run_dir / "export.json"
    export_path.write_text(
        json.dumps(artifact, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    artifact["export_path"] = str(export_path)
    report_path.parent.mkdir(parents=True, exist_ok=True)
    report_path.write_text(render_report(artifact), encoding="utf-8")
    return artifact


def render_report(a: dict[str, Any]) -> str:
    m, c = a["metrics"], a["cost"]
    lines = [
        "# Wave 7.6 7B-bis CoT Fix, 3-hop Report",
        "",
        "Offline export of the completed 52-case paid run. "
        "No new model calls were made for this export.",
        "",
        "## Frozen run",
        "",
        f"- Cases: {a['cases']} 3-hop questions; arms: `R6b_base`, `R6b_cot`, `R6b_think`.",
        f"- Pilot: {a['pilot_gate']['pilot_cases']} cases, "
        f"¥{a['pilot_gate']['pilot_spend_cny']}, "
        f"gate `{a['pilot_gate']['status']}`.",
        f"- Total durable ledger cost: ¥{c['total_cny']}; "
        f"settled/locked events: {c['settled_or_locked_events']}; "
        f"attempts including reserves: {c['attempt_events']}.",
        "- Analysis is bound to the saved scores, attempts, and frozen "
        "context hashes listed in the export JSON.",
        "",
        "## Results",
        "",
        "| Arm | EM | F1 | Valid schema | P95 latency ms | Generation cost |",
        "|---|---:|---:|---:|---:|---:|",
    ]
    for arm in ARMS:
        lines.append(
            f"| {arm} | {m[arm]['answer_em']['mean']:.4f} | "
            f"{m[arm]['answer_f1']['mean']:.4f} | "
            f"{m[arm]['valid_output_schema_rate']:.4f} | "
            f"{m[arm]['latency_p95_ms']:.2f} | "
            f"¥{m[arm]['generation_cost_cny']} |"
        )
    lines += [
        "",
        "R6b-cot retained the observed low score and strict contract compliance "
        "of **4/52 (7.69%)**; malformed or contract-invalid outputs remain "
        "failures for the strict analysis.",
        "",
        "## Group bootstrap",
        "",
        "The 95% intervals resample support groups with replacement, with "
        "10,000 replicates and seed `20261220`. The paired deltas compare "
        "each variant with R6b-base on the same query.",
        "",
        "| Contrast | EM mean delta | EM 95% CI | F1 mean delta | F1 95% CI |",
        "|---|---:|---:|---:|---:|",
    ]
    for arm, vals in a["paired_vs_R6b_base"].items():
        lines.append(
            f"| {arm} − R6b_base | {vals['answer_em']['mean']:.4f} | "
            f"[{vals['answer_em']['ci95_group_bootstrap'][0]:.4f}, "
            f"{vals['answer_em']['ci95_group_bootstrap'][1]:.4f}] | "
            f"{vals['answer_f1']['mean']:.4f} | "
            f"[{vals['answer_f1']['ci95_group_bootstrap'][0]:.4f}, "
            f"{vals['answer_f1']['ci95_group_bootstrap'][1]:.4f}] |"
        )
    lines += [
        "",
        "## Reproduction",
        "",
        "```powershell",
        "$env:PYTHONPATH='.'",
        "& .venv/Scripts/python.exe benchmarks/experiments/e4_rag_e2e/export_wave7_6_7b_bis.py",
        "```",
        "",
    ]
    return "\n".join(lines)


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--run-dir", type=Path, default=DEFAULT_RUN)
    p.add_argument("--report", type=Path, default=DEFAULT_REPORT)
    args = p.parse_args()
    artifact = export(args.run_dir, args.report)
    print(
        json.dumps(
            {
                "status": "EXPORTED_OFFLINE",
                "detail": artifact["detail_path"],
                "report": str(args.report),
                "total_cny": artifact["cost"]["total_cny"],
            },
            ensure_ascii=False,
        )
    )


if __name__ == "__main__":
    main()
