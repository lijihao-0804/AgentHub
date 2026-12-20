# ruff: noqa: E501
from __future__ import annotations

import hashlib
import json
import math
import random
from collections import Counter, defaultdict
from decimal import Decimal
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
WORK = ROOT / ".scratch/wave7.6-20261220/7c-bis-paid"
EVIDENCE = ROOT / "docs/reviews/evidence/exp-e49/tier3_router_23hop_evidence.json"
REPORT = ROOT / "docs/reviews/exp-e49-tier3-router-23hop-report.md"
ARMS = ("R1", "R3", "R6b", "R_tier3")
BOOTSTRAPS = 5000
SEED = 76023


def read_json(p):
    return json.loads(p.read_text(encoding="utf-8"))


def read_jsonl(p):
    rows = []
    bad = 0
    for line in p.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        try:
            rows.append(json.loads(line))
        except json.JSONDecodeError:
            bad += 1
    return rows, bad


def qhash(v):
    return hashlib.sha256(v.encode()).hexdigest()[:16]


def mean(rows, key):
    vals = [float(r[key]) for r in rows if r.get(key) is not None]
    return sum(vals) / len(vals) if vals else None


def percentile(vals, p):
    if not vals:
        return None
    vals = sorted(vals)
    x = (len(vals) - 1) * p
    lo, hi = math.floor(x), math.ceil(x)
    return vals[lo] if lo == hi else vals[lo] + (vals[hi] - vals[lo]) * (x - lo)


def pct(x):
    return "n/a" if x is None else f"{x * 100:.2f}%"


def metric(rows):
    return {
        "n": len(rows),
        "em": mean(rows, "answer_em"),
        "f1": mean(rows, "answer_f1"),
        "valid_output_schema_rate": mean(
            [{"x": int(r["valid_output_schema"])} for r in rows if "valid_output_schema" in r], "x"
        ),
    }


def bootstrap(scores, treatment, hop=None):
    groups = defaultdict(dict)
    for r in scores:
        if hop is None or r["hop"] == hop:
            groups[r["query_id"]][r["arm"]] = r
    pairs = [v for v in groups.values() if "R1" in v and treatment in v]
    rng = random.Random(SEED + (hop or 0) + sum(map(ord, treatment)))
    out = {"n_pairs": len(pairs), "baseline": "R1", "treatment": treatment}
    for key in ("answer_em", "answer_f1"):
        samples = []
        for _ in range(BOOTSTRAPS):
            pick = [pairs[rng.randrange(len(pairs))] for _ in pairs] if pairs else []
            samples.append(
                sum(float(x[treatment][key]) - float(x["R1"][key]) for x in pick) / len(pick)
                if pick
                else None
            )
        clean = [x for x in samples if x is not None]
        delta = mean([{"x": float(x[treatment][key]) - float(x["R1"][key])} for x in pairs], "x")
        out[key + "_delta"] = delta
        out[key + "_grouped_bootstrap_ci_95"] = [percentile(clean, 0.025), percentile(clean, 0.975)]
    return out


def main():
    summary = read_json(WORK / "summary.json")
    manifest = read_json(WORK / "manifest.json")
    scores, bs = read_jsonl(WORK / "scores.jsonl")
    details, bd = read_jsonl(WORK / "detail.jsonl")
    attempts, ba = read_jsonl(WORK / "attempts.jsonl")
    contexts, bc = read_jsonl(WORK / "e47-contexts.jsonl")
    if len(scores) != 480 or len({(r["query_id"], r["arm"]) for r in scores}) != 480:
        raise ValueError("expected 120x4 unique score rows")
    if {r["arm"] for r in contexts} != {"R1", "R3", "R6b"}:
        raise ValueError("capture contexts must contain only R1/R3/R6b")
    overall = metric(scores)
    byhop = {str(h): metric([r for r in scores if r["hop"] == h]) for h in (2, 3)}
    byarm = {a: metric([r for r in scores if r["arm"] == a]) for a in ARMS}
    settled = [r for r in attempts if r.get("event") == "settle"]
    settled_cost = sum(
        (Decimal(str(r.get("cost_cny") or 0)) for r in settled), Decimal(0)
    )
    calls = Counter(r["arm"] for r in scores)
    stages = Counter(str(r.get("logical_key", "")).split("/")[-1] for r in settled)
    routecost = {
        a: str(
            sum((Decimal(str(r.get("cost_cny") or 0)) for r in scores if r["arm"] == a), Decimal(0))
        )
        for a in ARMS
    }
    paired = {
        scope: {a: bootstrap(scores, a, h) for a in ARMS if a != "R1"}
        for scope, h in (("overall", None), ("2hop", 2), ("3hop", 3))
    }
    evidence = {
        "schema": "wave7.6-7c-bis-content-free-evidence-v1",
        "source_work_dir": str(WORK),
        "scope_sha256": summary["scope_sha256"],
        "train_sha256": summary["train_sha256"],
        "status": summary["status"],
        "model": manifest.get("model"),
        "pricing": manifest.get("pricing"),
        "cases": summary["cases"],
        "arms": list(ARMS),
        "pilot_gate": summary["pilot_gate"],
        "formal_runner_spend_cny": summary["spend_cny"],
        "settled_attempt_cost_cny": str(settled_cost),
        "overall": overall,
        "by_hop": byhop,
        "by_arm": byarm,
        "route_shares": {a: calls[a] / len(scores) for a in ARMS},
        "route_calls": dict(calls),
        "route_answer_cost_cny": routecost,
        "call_accounting": {
            "score_rows": len(scores),
            "settled_attempt_rows": len(settled),
            "stage_calls": dict(stages),
            "attempts_summary": summary.get("attempts"),
            "p95_settled_latency_ms": percentile(
                [float(r["latency_ms"]) for r in settled if r.get("latency_ms") is not None], 0.95
            ),
            "p95_answer_latency_ms": percentile(
                [float(r["latency_ms"]) for r in scores if r.get("latency_ms") is not None], 0.95
            ),
        },
        "paired_grouped_bootstrap_vs_R1": paired,
        "evidence_coverage": {
            "status": "UNAVAILABLE",
            "reason": (
                "No frozen relevance labels are present in scores/detail/contexts; "
                "cited IDs were not scored as coverage."
            ),
        },
        "historical_R4_1": summary.get("historical_R4.1"),
        "historical_comparison": "R4.1 is historical and unpaired.",
        "integrity": {
            "score_rows": len(scores),
            "detail_rows_read": len(details),
            "context_rows": len(contexts),
            "invalid_json_lines": {"scores": bs, "detail": bd, "attempts": ba, "contexts": bc},
        },
        "rows": [
            {
                "query_hash": qhash(r["query_id"]),
                "hop": r["hop"],
                "arm": r["arm"],
                "em": r["answer_em"],
                "f1": r["answer_f1"],
                "latency_ms": r.get("latency_ms"),
                "input_tokens": r.get("input_tokens"),
                "output_tokens": r.get("output_tokens"),
                "cost_cny": r.get("cost_cny"),
                "valid_output_schema": r.get("valid_output_schema"),
            }
            for r in scores
        ],
    }
    EVIDENCE.parent.mkdir(parents=True, exist_ok=True)
    EVIDENCE.write_text(json.dumps(evidence, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    lines = [
        "# Wave 7.6 7C 23-hop Tier3 Router Report",
        "",
        "## Run identity",
        "",
        f"- Status: **{summary['status']}**; 120 cases × 4 arms = {len(scores)} score rows.",
        f"- Model: `{manifest.get('model')}`; settled persisted cost: **¥{settled_cost}**; "
        f"formal runner subtotal: ¥{summary['spend_cny']}; "
        f"attempts: {summary.get('attempts')}.",
        f"- Scope SHA-256: `{summary['scope_sha256']}`; "
        f"train SHA-256: `{summary['train_sha256']}`.",
        f"- Pilot gate: **{summary['pilot_gate']['status']}**, 10 cases, "
        f"¥{summary['pilot_gate']['pilot_spend_cny']}.",
        "",
        "## Answer metrics",
        "",
        "| Slice | N | EM | F1 | Valid JSON |",
        "|---|---:|---:|---:|---:|",
    ]
    for label, item in [("Overall", overall), ("2-hop", byhop["2"]), ("3-hop", byhop["3"])]:
        lines.append(
            f"| {label} | {item['n']} | {pct(item['em'])} | {item['f1']:.4f} | "
            f"{pct(item['valid_output_schema_rate'])} |"
        )
    lines += [
        "",
        "### By arm",
        "",
        "| Arm | N | EM | F1 | Route share |",
        "|---|---:|---:|---:|---:|",
    ]
    for a in ARMS:
        lines.append(
            f"| {a} | {byarm[a]['n']} | {pct(byarm[a]['em'])} | "
            f"{byarm[a]['f1']:.4f} | {calls[a] / len(scores):.2%} |"
        )
    lines += [
        "",
        "## Paired grouped bootstrap CIs",
        "",
        "5,000 deterministic resamples of query groups; delta is treatment minus R1.",
        "",
    ]
    for scope in ("overall", "2hop", "3hop"):
        lines.append(f"### {scope}")
        for a, x in paired[scope].items():
            lines.append(
                f"- {a}: EM Δ {x['answer_em_delta']:.4f} "
                f"CI {x['answer_em_grouped_bootstrap_ci_95']}; "
                f"F1 Δ {x['answer_f1_delta']:.4f} "
                f"CI {x['answer_f1_grouped_bootstrap_ci_95']}"
            )
    lines += [
        "",
        "## Calls, cost and latency",
        "",
        f"- Score rows: {len(scores)}; settled attempt rows: {len(settled)}; "
        f"summary attempts: {summary.get('attempts')}.",
        f"- Answer P95 latency: "
        f"{evidence['call_accounting']['p95_answer_latency_ms']:.2f} ms; "
        f"settled-attempt P95: "
        f"{evidence['call_accounting']['p95_settled_latency_ms']:.2f} ms.",
        f"- Route answer costs: {routecost}.",
        "- Evidence coverage: unavailable because no frozen relevance labels were supplied.",
        "",
        "## Historical comparator",
        "",
        "R4.1 comes from the historical P1-05 artifact and is explicitly **unpaired**; "
        "it is not a paired arm of this 120-case run.",
        "",
        f"- Content-free evidence: `{EVIDENCE}`.",
    ]
    REPORT.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(
        json.dumps(
            {
                "status": summary["status"],
                "score_rows": len(scores),
                "evidence": str(EVIDENCE),
                "report": str(REPORT),
            },
            ensure_ascii=False,
        )
    )


if __name__ == "__main__":
    main()
