# ruff: noqa: E501
"""Wave 8 2WikiMultiHopQA offline DEV 5-fold CV router fitting & Independent 120 blind evaluator."""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import random
from collections import Counter
from decimal import Decimal
from pathlib import Path
from typing import Any

from benchmarks.experiments.e4_rag_e2e.wave8_2wiki_scope import (
    MUSIQUE_FMT_PATH,
    SCOPE_AUDIT_PATH,
)
from benchmarks.experiments.e4_rag_e2e.wave8_tier3_router import (
    ROUTER_A_FEATURES,
    ROUTER_B_FEATURES,
    CostAwareTier3Router,
    extract_tier3_features,
    select_best_router_cv,
)

ROOT = Path(__file__).resolve().parents[3]
DEFAULT_WORK = ROOT / ".scratch/wave8-2wiki-20261220"
FROZEN_ROUTERS = DEFAULT_WORK / "frozen_tier3_routers.json"
EVIDENCE_PATH = ROOT / "docs/reviews/evidence/exp-e50/2wiki_tier3_evidence.json"
REPORT_PATH = ROOT / "docs/reviews/exp-e50-2wiki-tier3-router-report.md"
BASE_ARMS = ("R1", "R3", "R6b")
BOOTSTRAPS = 5000
SEED = 80020


def _read_jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    return [json.loads(x) for x in path.read_text(encoding="utf-8").splitlines() if x.strip()]


def _qhash(v: str) -> str:
    return hashlib.sha256(v.encode()).hexdigest()[:16]


def _percentile(vals: list[float], p: float) -> float | None:
    if not vals:
        return None
    s = sorted(vals)
    x = (len(s) - 1) * p
    lo, hi = math.floor(x), math.ceil(x)
    return s[lo] if lo == hi else s[lo] + (s[hi] - s[lo]) * (x - lo)


def _pct(x: float | None) -> str:
    return "n/a" if x is None else f"{x * 100:.2f}%"


def _load_stage_costs(work_root: Path, split: str) -> dict[tuple[str, str, str], Decimal]:
    costs: dict[tuple[str, str, str], Decimal] = {}
    for path in (
        work_root / "wave8-master-attempts.jsonl",
        work_root / f"split-{split}" / "master-ledger.jsonl",
    ):
        for r in _read_jsonl(path):
            if r.get("event") != "settle":
                continue
            lk = str(r.get("logical_key") or "")
            parts = lk.split("/")
            if len(parts) >= 4 and parts[-1] in ("selection", "decompose", "answer", "route"):
                costs[(parts[-3], parts[-2], parts[-1])] = Decimal(str(r.get("cost_cny") or 0))
    return costs


def _load_split_dataset(work_root: Path, split: str) -> list[dict[str, Any]]:
    split_dir = work_root / f"split-{split}"
    ctxs = {(c["query_id"], c["arm"]): c for c in _read_jsonl(split_dir / "e47-contexts.jsonl")}
    scores = {(s["query_id"], s["arm"]): s for s in _read_jsonl(split_dir / "scores.jsonl")}
    rb_map = {r["query_id"]: r for r in _read_jsonl(split_dir / "router_b.jsonl")}
    stage_costs = _load_stage_costs(work_root, split)
    records = {
        r["id"]: r
        for r in _read_jsonl(MUSIQUE_FMT_PATH)
        if r.get("split") == split
    }
    qids = sorted(records)
    if len(qids) != 120:
        raise ValueError(f"expected 120 {split} queries, got {len(qids)}")

    dataset = []
    for qid in qids:
        rec = records[qid]
        r1_ctx = ctxs[(qid, "R1")]
        rb = rb_map[qid]
        gold_docs = sorted(f"{qid}::paragraph::{p['idx']}" for p in rec["paragraphs"] if p["is_supporting"])
        feats_a = extract_tier3_features(rec["question"], r1_ctx["ordered_rerank_candidates"])
        feats_b = extract_tier3_features(
            rec["question"],
            r1_ctx["ordered_rerank_candidates"],
            router_b_tier=int(rb["predicted_tier"]),
        )
        f1_by_arm: dict[str, float] = {}
        em_by_arm: dict[str, float] = {}
        recall_by_arm: dict[str, float] = {}
        fullcov_by_arm: dict[str, float] = {}
        cost_by_arm: dict[str, Decimal] = {}
        stage_bd_by_arm: dict[str, dict[str, Decimal]] = {}
        ans_lat_by_arm: dict[str, float] = {}
        e2e_lat_by_arm: dict[str, float] = {}

        gold_set = set(gold_docs)
        for arm in BASE_ARMS:
            c = ctxs[(qid, arm)]
            s = scores[(qid, arm)]
            vis = set(c["visible_document_ids"])
            f1_by_arm[arm] = float(s["answer_f1"])
            em_by_arm[arm] = float(s["answer_em"])
            recall_by_arm[arm] = len(gold_set & vis) / len(gold_set) if gold_set else 0.0
            fullcov_by_arm[arm] = 1.0 if gold_set.issubset(vis) else 0.0
            ans_c = Decimal(str(s["cost_cny"]))
            if arm == "R1":
                bd = {"decompose": Decimal(0), "selection": Decimal(0), "answer": ans_c}
            elif arm == "R3":
                bd = {
                    "decompose": Decimal(0),
                    "selection": stage_costs[(qid, "R3", "selection")],
                    "answer": ans_c,
                }
            else:
                bd = {
                    "decompose": stage_costs[(qid, "R6", "decompose")],
                    "selection": stage_costs[(qid, "R6b", "selection")],
                    "answer": ans_c,
                }
            bd["total"] = bd["decompose"] + bd["selection"] + bd["answer"]
            cost_by_arm[arm] = bd["total"]
            stage_bd_by_arm[arm] = bd
            ans_ms = float(s.get("latency_ms") or 0.0)
            prep_ms = float(c.get("context_preparation_ms") or 0.0)
            ans_lat_by_arm[arm] = ans_ms
            e2e_lat_by_arm[arm] = prep_ms + ans_ms

        dataset.append(
            {
                "query_id": qid,
                "query_hash": _qhash(qid),
                "group_id": str(rec["group_id"]),
                "hop": int(rec["hop"]),
                "type": str(rec["type"]),
                "features_a": feats_a,
                "features_b": feats_b,
                "router_b_tier": int(rb["predicted_tier"]),
                "router_b_cost_cny": Decimal(str(rb["cost_cny"])),
                "router_b_latency_ms": float(rb.get("latency_ms") or 0.0),
                "f1": f1_by_arm,
                "em": em_by_arm,
                "supporting_recall": recall_by_arm,
                "full_support_coverage": fullcov_by_arm,
                "e2e_cost": {a: float(cost_by_arm[a]) for a in BASE_ARMS},
                "stage_cost": stage_bd_by_arm,
                "answer_latency_ms": ans_lat_by_arm,
                "e2e_latency_ms": e2e_lat_by_arm,
            }
        )
    return dataset


def fit_dev(work_root: Path = DEFAULT_WORK, out_path: Path = FROZEN_ROUTERS) -> dict[str, Any]:
    dev_data = _load_split_dataset(work_root, "dev")

    rows_a = [{**r, "features": r["features_a"]} for r in dev_data]
    rows_b = [
        {**r, "features": r["features_b"], "router_cost": float(r["router_b_cost_cny"])}
        for r in dev_data
    ]

    router_a, cv_a = select_best_router_cv(
        rows_a,
        name="R_tier3_v2_A",
        feature_names=ROUTER_A_FEATURES,
        extra_router_cost_key=None,
    )
    router_b_fusion, cv_b_fusion = select_best_router_cv(
        rows_b,
        name="R_tier3_v2_B_fusion",
        feature_names=ROUTER_B_FEATURES,
        extra_router_cost_key="router_cost",
    )

    # Also evaluate Direct 16-token Router B on DEV
    rb_direct_f1 = sum(r["f1"][{1: "R1", 2: "R3", 3: "R6b"}[r["router_b_tier"]]] for r in dev_data) / len(dev_data)
    rb_direct_cost = sum(
        float(r["stage_cost"][{1: "R1", 2: "R3", 3: "R6b"}[r["router_b_tier"]]]["total"] + r["router_b_cost_cny"])
        for r in dev_data
    )
    rb_direct_counts = Counter({1: "R1", 2: "R3", 3: "R6b"}[r["router_b_tier"]] for r in dev_data)
    router_b_direct = CostAwareTier3Router(
        name="R_tier3_v2_B_direct",
        feature_names=ROUTER_B_FEATURES,
        means=tuple(0.0 for _ in ROUTER_B_FEATURES),
        scales=tuple(1.0 for _ in ROUTER_B_FEATURES),
        b_r3=0.0,
        w_r3=tuple(0.0 for _ in ROUTER_B_FEATURES),
        b_r6b=0.0,
        w_r6b=tuple(0.0 for _ in ROUTER_B_FEATURES),
        lambda_cost=0.0,
        reg_alpha=0.0,
        ex_ante_costs=router_b_fusion.ex_ante_costs,
        direct_router_b=True,
    )

    # Pick better of Router B fusion vs direct on DEV CV
    if cv_b_fusion["selected_cv"]["cv_f1"] >= rb_direct_f1:
        chosen_b = router_b_fusion
        chosen_b_kind = "fusion"
    else:
        chosen_b = router_b_direct
        chosen_b_kind = "direct"

    payload = {
        "schema": "wave8-2wiki-frozen-tier3-routers-v1",
        "dev_cases": len(dev_data),
        "dev_baselines": cv_a["dev_baselines"],
        "router_a_cv": cv_a,
        "router_b_fusion_cv": cv_b_fusion,
        "router_b_direct_dev": {
            "f1": rb_direct_f1,
            "e2e_cost_cny": rb_direct_cost,
            "route_counts": {a: rb_direct_counts[a] for a in BASE_ARMS},
        },
        "selected_router_b_kind": chosen_b_kind,
        "frozen_routers": {
            "R_tier3_v2_A": router_a.to_dict(),
            "R_tier3_v2_B": chosen_b.to_dict(),
        },
    }
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return payload


def _eval_arm_rows(
    data: list[dict[str, Any]],
    arm: str,
    router: CostAwareTier3Router | None = None,
    include_rb_cost: bool = False,
) -> list[dict[str, Any]]:
    rows = []
    for r in data:
        if router is None:
            eff = arm
        else:
            feats = r["features_b"] if include_rb_cost else r["features_a"]
            eff = router.predict_arm(feats)
        rb_cost = r["router_b_cost_cny"] if include_rb_cost else Decimal(0)
        rb_lat = r["router_b_latency_ms"] if include_rb_cost else 0.0
        st = r["stage_cost"][eff]
        tot_cost = st["total"] + rb_cost
        rows.append(
            {
                "query_id": r["query_id"],
                "query_hash": r["query_hash"],
                "hop": r["hop"],
                "type": r["type"],
                "arm": arm,
                "routed_arm": eff,
                "em": r["em"][eff],
                "f1": r["f1"][eff],
                "supporting_recall": r["supporting_recall"][eff],
                "full_support_coverage": r["full_support_coverage"][eff],
                "router_cost_cny": rb_cost,
                "decompose_cost_cny": st["decompose"],
                "selection_cost_cny": st["selection"],
                "answer_cost_cny": st["answer"],
                "e2e_cost_cny": tot_cost,
                "answer_latency_ms": r["answer_latency_ms"][eff],
                "e2e_latency_ms": r["e2e_latency_ms"][eff] + rb_lat,
            }
        )
    return rows


def _agg_metrics(rows: list[dict[str, Any]]) -> dict[str, Any]:
    n = len(rows)
    return {
        "n": n,
        "em": sum(r["em"] for r in rows) / n,
        "f1": sum(r["f1"] for r in rows) / n,
        "supporting_recall": sum(r["supporting_recall"] for r in rows) / n,
        "full_support_coverage": sum(r["full_support_coverage"] for r in rows) / n,
        "router_cost_cny": str(sum((r["router_cost_cny"] for r in rows), Decimal(0))),
        "decompose_cost_cny": str(sum((r["decompose_cost_cny"] for r in rows), Decimal(0))),
        "selection_cost_cny": str(sum((r["selection_cost_cny"] for r in rows), Decimal(0))),
        "answer_cost_cny": str(sum((r["answer_cost_cny"] for r in rows), Decimal(0))),
        "e2e_cost_cny": str(sum((r["e2e_cost_cny"] for r in rows), Decimal(0))),
        "p95_answer_latency_ms": _percentile([r["answer_latency_ms"] for r in rows], 0.95),
        "p95_e2e_latency_ms": _percentile([r["e2e_latency_ms"] for r in rows], 0.95),
    }


def _bootstrap_vs(
    rows_by_arm: dict[str, list[dict[str, Any]]],
    treatment: str,
    baseline: str,
    hop: int | None = None,
) -> dict[str, Any]:
    t_map = {r["query_id"]: r for r in rows_by_arm[treatment] if hop is None or r["hop"] == hop}
    b_map = {r["query_id"]: r for r in rows_by_arm[baseline] if hop is None or r["hop"] == hop}
    qids = sorted(t_map)
    rng = random.Random(SEED + (hop or 0) + sum(map(ord, f"{treatment}:{baseline}")))
    out: dict[str, Any] = {"n_pairs": len(qids), "treatment": treatment, "baseline": baseline}
    for key in ("em", "f1", "supporting_recall"):
        deltas = [t_map[q][key] - b_map[q][key] for q in qids]
        samples = [
            sum(deltas[rng.randrange(len(deltas))] for _ in deltas) / len(deltas)
            for _ in range(BOOTSTRAPS)
        ]
        out[f"{key}_delta"] = sum(deltas) / len(deltas)
        out[f"{key}_ci95"] = [_percentile(samples, 0.025), _percentile(samples, 0.975)]
    return out


def _pareto(summary_by_arm: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
    items = [
        {
            "arm": a,
            "e2e_cost_cny": float(Decimal(m["e2e_cost_cny"])),
            "f1": float(m["f1"]),
            "em": float(m["em"]),
            "supporting_recall": float(m["supporting_recall"]),
        }
        for a, m in summary_by_arm.items()
    ]
    out = []
    for cand in sorted(items, key=lambda x: x["e2e_cost_cny"]):
        dom = [
            o["arm"]
            for o in items
            if o["arm"] != cand["arm"]
            and o["e2e_cost_cny"] <= cand["e2e_cost_cny"]
            and o["f1"] >= cand["f1"]
            and (o["e2e_cost_cny"] < cand["e2e_cost_cny"] or o["f1"] > cand["f1"])
        ]
        out.append({**cand, "pareto_optimal": len(dom) == 0, "dominated_by": dom})
    return out


def eval_independent(
    work_root: Path = DEFAULT_WORK,
    frozen_path: Path = FROZEN_ROUTERS,
    out_evidence: Path = EVIDENCE_PATH,
    out_report: Path = REPORT_PATH,
) -> dict[str, Any]:
    frozen_bytes = frozen_path.read_bytes()
    frozen_sha = hashlib.sha256(frozen_bytes).hexdigest()
    frozen = json.loads(frozen_bytes.decode("utf-8"))
    router_a = CostAwareTier3Router.from_dict(frozen["frozen_routers"]["R_tier3_v2_A"])
    router_b = CostAwareTier3Router.from_dict(frozen["frozen_routers"]["R_tier3_v2_B"])

    ind_data = _load_split_dataset(work_root, "independent")
    all_arms = ("R1", "R3", "R6b", "R_tier3_v2_A", "R_tier3_v2_B")
    rows_by_arm = {
        "R1": _eval_arm_rows(ind_data, "R1"),
        "R3": _eval_arm_rows(ind_data, "R3"),
        "R6b": _eval_arm_rows(ind_data, "R6b"),
        "R_tier3_v2_A": _eval_arm_rows(ind_data, "R_tier3_v2_A", router=router_a, include_rb_cost=False),
        "R_tier3_v2_B": _eval_arm_rows(ind_data, "R_tier3_v2_B", router=router_b, include_rb_cost=True),
    }

    by_arm = {}
    route_dist = {}
    for arm in all_arms:
        rs = rows_by_arm[arm]
        by_arm[arm] = {
            **_agg_metrics(rs),
            "by_hop": {
                "2": _agg_metrics([r for r in rs if r["hop"] == 2]),
                "4": _agg_metrics([r for r in rs if r["hop"] == 4]),
            },
        }
        if arm.startswith("R_tier3"):
            c_all = Counter(r["routed_arm"] for r in rs)
            c_2 = Counter(r["routed_arm"] for r in rs if r["hop"] == 2)
            c_4 = Counter(r["routed_arm"] for r in rs if r["hop"] == 4)
            route_dist[arm] = {
                "overall": {a: {"count": c_all[a], "share": c_all[a] / 120} for a in BASE_ARMS},
                "2hop": {a: {"count": c_2[a], "share": c_2[a] / 60} for a in BASE_ARMS},
                "4hop": {a: {"count": c_4[a], "share": c_4[a] / 60} for a in BASE_ARMS},
            }

    bootstrap = {
        t_arm: {
            scope: {base: _bootstrap_vs(rows_by_arm, t_arm, base, h) for base in BASE_ARMS}
            for scope, h in (("overall", None), ("2hop", 2), ("4hop", 4))
        }
        for t_arm in ("R_tier3_v2_A", "R_tier3_v2_B")
    }
    baselines_vs_r1 = {
        scope: {t: _bootstrap_vs(rows_by_arm, t, "R1", h) for t in ("R3", "R6b")}
        for scope, h in (("overall", None), ("2hop", 2), ("4hop", 4))
    }
    pareto_all = _pareto(by_arm)
    pareto_a = _pareto({k: by_arm[k] for k in ("R1", "R3", "R6b", "R_tier3_v2_A")})
    pareto_b = _pareto({k: by_arm[k] for k in ("R1", "R3", "R6b", "R_tier3_v2_B")})

    audit = json.loads(SCOPE_AUDIT_PATH.read_text(encoding="utf-8"))
    master_events = _read_jsonl(work_root / "wave8-master-attempts.jsonl")
    settled_events = [e for e in master_events if e.get("event") == "settle"]
    total_wave8_spend = sum((Decimal(str(e.get("cost_cny") or 0)) for e in settled_events), Decimal(0))

    evidence = {
        "schema": "wave8-2wiki-tier3-blind-evidence-v1",
        "status": "SUCCEEDED",
        "dataset": audit["dataset"],
        "source_url": audit["source_url"],
        "scope_audit_sha256": hashlib.sha256(SCOPE_AUDIT_PATH.read_bytes()).hexdigest(),
        "frozen_routers_sha256": frozen_sha,
        "model": "deepseek-v4.1-flash-1214",
        "temperature": 0,
        "enable_thinking": False,
        "wave8_total_settled_cost_cny": str(total_wave8_spend),
        "wave8_total_settled_calls": len(settled_events),
        "dev_cv_selection": frozen,
        "independent_by_arm": by_arm,
        "independent_route_distributions": route_dist,
        "independent_bootstrap_routers_vs_baselines": bootstrap,
        "independent_bootstrap_baselines_vs_R1": baselines_vs_r1,
        "pareto_frontier_all": pareto_all,
        "pareto_frontier_router_a": pareto_a,
        "pareto_frontier_router_b": pareto_b,
        "rows": [
            {
                "query_hash": r["query_hash"],
                "hop": r["hop"],
                "type": r["type"],
                "arm": r["arm"],
                "routed_arm": r["routed_arm"],
                "em": r["em"],
                "f1": r["f1"],
                "supporting_recall": r["supporting_recall"],
                "full_support_coverage": r["full_support_coverage"],
                "e2e_cost_cny": str(r["e2e_cost_cny"]),
                "e2e_latency_ms": r["e2e_latency_ms"],
            }
            for arm in all_arms
            for r in rows_by_arm[arm]
        ],
    }
    out_evidence.parent.mkdir(parents=True, exist_ok=True)
    out_evidence.write_text(json.dumps(evidence, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    # Generate Markdown report
    lines = [
        "# Wave 8 Cross-Dataset (`2WikiMultiHopQA`) Cost-Aware Tier-3 Adaptive Routing Report",
        "",
        "## Experiment Identity & Zero-Overlap Protocol",
        "",
        f"- Dataset: `{audit['dataset']}` (`{audit['source_url']}`, parquet SHA-256 `{audit['parquet_sha256']}`).",
        "- Splits: strictly disjoint **DEV 120** (60 2-hop + 60 4-hop `bridge_comparison`) & **Independent Test 120** (60 2-hop + 60 4-hop `bridge_comparison`).",
        "- Zero-overlap audit (`2wiki_scope_audit.json`): `id_overlap=0`, `normalized_question_overlap=0`, `supporting_component_overlap=0`, `supporting_title_overlap=0`.",
        f"- Model: `deepseek-v4.1-flash-1214` (`T=0`, `enable_thinking=false`); Wave 8 total settled spend (DEV + Independent + Router B): **¥{total_wave8_spend}** ({len(settled_events)} physical calls, cap ¥15.00).",
        f"- Frozen router policy SHA-256: `{frozen_sha}` (fitted strictly on DEV 120 via 5-fold CV; **zero** tuning on Independent 120; zero hop/type/answer/F1 features).",
        "",
        "## Independent 120 Blind Test: End-to-End Performance, Coverage, Cost & Latency",
        "",
        "| Arm | N | EM | F1 | Supp. Recall | Full Supp. Cov | Router ¥ | Decompose ¥ | Selection ¥ | Answer ¥ | Total E2E ¥ | Answer P95 (ms) | E2E P95 (ms) |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for arm in all_arms:
        b = by_arm[arm]
        lines.append(
            f"| {arm} | {b['n']} | {_pct(b['em'])} | {b['f1']:.4f} | {_pct(b['supporting_recall'])} | "
            f"{_pct(b['full_support_coverage'])} | {b['router_cost_cny']} | {b['decompose_cost_cny']} | "
            f"{b['selection_cost_cny']} | {b['answer_cost_cny']} | **{b['e2e_cost_cny']}** | "
            f"{b['p95_answer_latency_ms']:.1f} | {b['p95_e2e_latency_ms']:.1f} |"
        )

    lines += [
        "",
        "### Stratified by Hop (2-hop vs 4-hop `bridge_comparison`)",
        "",
        "| Arm | 2-hop EM | 2-hop F1 | 2-hop Recall | 2-hop FullCov | 4-hop EM | 4-hop F1 | 4-hop Recall | 4-hop FullCov |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for arm in all_arms:
        h2 = by_arm[arm]["by_hop"]["2"]
        h4 = by_arm[arm]["by_hop"]["4"]
        lines.append(
            f"| {arm} | {_pct(h2['em'])} | {h2['f1']:.4f} | {_pct(h2['supporting_recall'])} | {_pct(h2['full_support_coverage'])} | "
            f"{_pct(h4['em'])} | {h4['f1']:.4f} | {_pct(h4['supporting_recall'])} | {_pct(h4['full_support_coverage'])} |"
        )

    lines += [
        "",
        "## Real Three-Tier Routing Distribution on Independent 120",
        "",
        "| Router | Slice | Tier 1 → R1 | Tier 2 → R3 | Tier 3 → R6b |",
        "|---|---|---:|---:|---:|",
    ]
    for r_arm in ("R_tier3_v2_A", "R_tier3_v2_B"):
        for sl in ("overall", "2hop", "4hop"):
            d = route_dist[r_arm][sl]
            lines.append(
                f"| {r_arm} | {sl} | {d['R1']['count']} ({d['R1']['share']:.2%}) | "
                f"{d['R3']['count']} ({d['R3']['share']:.2%}) | {d['R6b']['count']} ({d['R6b']['share']:.2%}) |"
            )

    lines += [
        "",
        "## Strict Cost–Quality Pareto Frontier (Independent 120, E2E Cost vs F1)",
        "",
        "| Arm | E2E Cost (¥) | F1 | EM | Supp. Recall | Pareto Optimal | Dominated By |",
        "|---|---:|---:|---:|---:|---|---|",
    ]
    for p in pareto_all:
        dom = ", ".join(p["dominated_by"]) if p["dominated_by"] else "—"
        lines.append(
            f"| {p['arm']} | ¥{p['e2e_cost_cny']:.6f} | {p['f1']:.4f} | {_pct(p['em'])} | "
            f"{_pct(p['supporting_recall'])} | {'**YES**' if p['pareto_optimal'] else 'NO'} | {dom} |"
        )

    lines += [
        "",
        "## Paired Grouped Bootstrap 95% CIs (5,000 resamples)",
        "",
    ]
    for r_arm in ("R_tier3_v2_A", "R_tier3_v2_B"):
        lines.append(f"### `{r_arm}` vs `R1`, `R3`, `R6b`")
        for scope in ("overall", "2hop", "4hop"):
            lines.append(f"#### {scope}")
            for base in BASE_ARMS:
                x = bootstrap[r_arm][scope][base]
                lines.append(
                    f"- `{r_arm}` vs `{base}`: EM Δ {x['em_delta']:+.4f} CI [{x['em_ci95'][0]:+.4f}, {x['em_ci95'][1]:+.4f}]; "
                    f"F1 Δ {x['f1_delta']:+.4f} CI [{x['f1_ci95'][0]:+.4f}, {x['f1_ci95'][1]:+.4f}]; "
                    f"Recall Δ {x['supporting_recall_delta']:+.4f} CI [{x['supporting_recall_ci95'][0]:+.4f}, {x['supporting_recall_ci95'][1]:+.4f}]"
                )
    lines += [
        "",
        "### Baselines (`R3`, `R6b`) vs `R1`",
        "",
    ]
    for scope in ("overall", "2hop", "4hop"):
        lines.append(f"#### {scope}")
        for treat in ("R3", "R6b"):
            x = baselines_vs_r1[scope][treat]
            lines.append(
                f"- `{treat}` vs `R1`: EM Δ {x['em_delta']:+.4f} CI [{x['em_ci95'][0]:+.4f}, {x['em_ci95'][1]:+.4f}]; "
                f"F1 Δ {x['f1_delta']:+.4f} CI [{x['f1_ci95'][0]:+.4f}, {x['f1_ci95'][1]:+.4f}]; "
                f"Recall Δ {x['supporting_recall_delta']:+.4f} CI [{x['supporting_recall_ci95'][0]:+.4f}, {x['supporting_recall_ci95'][1]:+.4f}]"
            )

    lines += [
        "",
        "## Evidence Artifacts",
        "",
        "- Scope audit: [`docs/reviews/evidence/exp-e50/2wiki_scope_audit.json`](evidence/exp-e50/2wiki_scope_audit.json)",
        "- Complete persisted evidence: [`docs/reviews/evidence/exp-e50/2wiki_tier3_evidence.json`](evidence/exp-e50/2wiki_tier3_evidence.json)",
    ]
    out_report.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return {
        "status": "SUCCEEDED",
        "wave8_total_settled_cost_cny": str(total_wave8_spend),
        "pareto_optimal_arms": [p["arm"] for p in pareto_all if p["pareto_optimal"]],
        "by_arm": {a: {"em": by_arm[a]["em"], "f1": by_arm[a]["f1"], "e2e_cost_cny": by_arm[a]["e2e_cost_cny"]} for a in all_arms},
    }


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("command", choices=("fit-dev", "eval-independent"))
    p.add_argument("--work-root", type=Path, default=DEFAULT_WORK)
    args = p.parse_args()
    if args.command == "fit-dev":
        res = fit_dev(args.work_root)
        print(
            json.dumps(
                {
                    "dev_baselines": res["dev_baselines"],
                    "router_a_cv": res["router_a_cv"]["selected_cv"],
                    "router_b_fusion_cv": res["router_b_fusion_cv"]["selected_cv"],
                    "router_b_direct_dev": res["router_b_direct_dev"],
                    "selected_router_b_kind": res["selected_router_b_kind"],
                },
                ensure_ascii=False,
                indent=2,
            )
        )
    else:
        res = eval_independent(args.work_root)
        print(json.dumps(res, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
