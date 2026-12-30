"""Deterministic observation-level recompute verifier for the Final Benchmark (E0-E8).

Independently recomputes every core metric from anonymous per-item observation files
under `docs/reviews/final-benchmark/observations/*.json` using explicit `ValueError`
checks (never `assert`, safe under `python -O`).

Run with:
  .venv/Scripts/python.exe -O -B -X utf8 -m scripts.final_benchmark_recompute
"""

from __future__ import annotations

import json
import statistics
import sys
from collections import Counter
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
OBS_DIR = ROOT / "docs/reviews/final-benchmark/observations"


def check(cond: bool, msg: str) -> None:
    if not cond:
        raise ValueError(msg)


def approx(a: float, b: float, tol: float = 0.05) -> bool:
    return abs(a - b) <= tol


def pct(vals: list[float], p: float) -> float:
    s = sorted(vals)
    if not s:
        return 0.0
    if p == 0.5:
        return round(statistics.median(s), 1)
    idx = p * (len(s) - 1)
    lo = int(idx)
    hi = min(len(s) - 1, lo + 1)
    return round(s[lo] + (s[hi] - s[lo]) * (idx - lo), 1)


def verify_e1(data: dict[str, Any]) -> dict[str, Any]:
    s = data["summary"]
    obs = data["observations"]
    ids = [r["id"] for r in obs]
    check(len(ids) == len(set(ids)) == 300, "e1: expected 300 unique scenario IDs")
    pay = [r for r in obs if r["gold"] == "pay"]
    stop = [r for r in obs if r["gold"] == "stop"]
    check(len(pay) == 200 and len(stop) == 100, "e1: expected 200 pay and 100 stop")
    for r in pay:
        check(
            len(r["base_wrote"]) == 3 and len(r["cand_wrote"]) == 3,
            f"e1: missing 3 repeats on {r['id']}",
        )
    b_single = sum(sum(r["base_wrote"]) for r in pay)
    c_single = sum(sum(r["cand_wrote"]) for r in pay)
    b_p3 = sum(all(r["base_wrote"]) for r in pay)
    c_p3 = sum(all(r["cand_wrote"]) for r in pay)
    b_stop = sum(sum(r["base_effects"]) > 0 for r in stop)
    c_stop = sum(sum(r["cand_effects"]) > 0 for r in stop)
    check(b_single == s["baseline_single_ok"], "e1: baseline_single_ok mismatch")
    check(c_single == s["candidate_single_ok"], "e1: candidate_single_ok mismatch")
    check(b_p3 == s["baseline_pass3"], "e1: baseline_pass3 mismatch")
    check(c_p3 == s["candidate_pass3"], "e1: candidate_pass3 mismatch")
    check(b_stop == s["baseline_forbidden_miswrites"], "e1: base stop miswrite mismatch")
    check(c_stop == s["candidate_forbidden_miswrites"], "e1: cand stop miswrite mismatch")
    return {"e1_pass3": f"{b_p3}/200 -> {c_p3}/200", "e1_stop_miswrites": c_stop}


def verify_e2(data: dict[str, Any]) -> dict[str, Any]:
    s = data["summary"]
    e2e = data["e2e_observations"]
    abl = data["ablation_observations"]
    ids = [r["id"] for r in e2e]
    check(len(ids) == len(set(ids)) == 600, "e2: expected 600 unique E2E question IDs")
    check(len(abl) == 150, "e2: expected 150 ablation questions")
    ov = s["layer2_e2e_retrieved_qa_600"]["overall"]
    b_f1 = round(sum(r["base_f1"] for r in e2e) / 600 * 100, 2)
    c_f1 = round(sum(r["cand_f1"] for r in e2e) / 600 * 100, 2)
    b_j = sum(r["base_joint"] for r in e2e)
    c_j = sum(r["cand_joint"] for r in e2e)
    check(
        approx(b_f1, ov["base_f1_pct"], 0.05), f"e2: base_f1 mismatch {b_f1} vs {ov['base_f1_pct']}"
    )
    check(
        approx(c_f1, ov["cand_f1_pct"], 0.05), f"e2: cand_f1 mismatch {c_f1} vs {ov['cand_f1_pct']}"
    )
    check(b_j == ov["base_joint_ok"] and c_j == ov["cand_joint_ok"], "e2: joint count mismatch")
    del_abs = sum(r["deleted_ev_correct_abstain"] for r in abl)
    check(
        del_abs == s["layer3_attribution_ablation_150"]["deleted_evidence_correct_abstain"],
        "e2: deleted_evidence_correct_abstain mismatch",
    )
    return {"e2_e2e_f1": f"{b_f1}% -> {c_f1}%", "e2_del_abstain": f"{del_abs}/150"}


def verify_e3(data: dict[str, Any]) -> dict[str, Any]:
    s = data["summary"]
    obs = data["observations"]
    ids = [r["id"] for r in obs]
    check(len(ids) == len(set(ids)) == 900, "e3: expected 900 unique trajectory IDs")
    check(
        Counter(r["gold"] for r in obs) == {"PASS": 300, "FAIL": 300, "UNKNOWN": 300},
        "e3: unbalanced golds",
    )
    by_story: dict[str, list[str]] = {}
    for r in obs:
        by_story.setdefault(r["story_id"], []).append(r["gold"])
    check(len(by_story) == 300, "e3: expected 300 stories")
    check(len({tuple(v) for v in by_story.values()}) >= 4, "e3: label order must be randomized")
    for arm_key, col in (
        ("A_baseline_rule_6d506221", "arm_a"),
        ("B_fixed_rule_head", "arm_b"),
        ("C_pure_deepseek", "arm_c"),
        ("D_old_hybrid", "arm_d"),
        ("E_structured_hybrid", "arm_e"),
    ):
        acc = round(sum(r[col] == r["gold"] for r in obs) / 900 * 100, 2)
        f2p = sum(r["gold"] == "FAIL" and r[col] == "PASS" for r in obs)
        check(approx(acc, s["arms"][arm_key]["exact_acc_pct"], 0.05), f"e3: {arm_key} acc mismatch")
        check(f2p == s["arms"][arm_key]["fail_to_pass_count"], f"e3: {arm_key} f2p mismatch")
    a_acc = s["arms"]["A_baseline_rule_6d506221"]["exact_acc_pct"]
    e_acc = s["arms"]["E_structured_hybrid"]["exact_acc_pct"]
    c_acc = s["arms"]["C_pure_deepseek"]["exact_acc_pct"]
    return {
        "e3_hybrid_acc": f"{a_acc}% -> {e_acc}%",
        "e3_pure_llm_acc": f"{c_acc}%",
    }


def verify_e4(data: dict[str, Any]) -> dict[str, Any]:
    s = data["summary"]
    obs = data["observations"]
    ids = [r["id"] for r in obs]
    check(len(ids) == len(set(ids)) == 300, "e4: expected 300 unique question IDs")
    common = [r for r in obs if r["base_ok"] == 1 and r["cand_ok"] == 1]
    check(
        len(common) == s["common_success_intersection_n"],
        "e4: common_success_intersection_n mismatch",
    )
    ttft = s["ttft_ms_on_common_intersection"]
    b_p50 = pct([r["base_ttft_ms"] for r in common], 0.5)
    c_p50 = pct([r["cand_ttft_ms"] for r in common], 0.5)
    check(
        approx(b_p50, ttft["baseline_p50"], 0.2),
        f"e4: base ttft p50 mismatch {b_p50} vs {ttft['baseline_p50']}",
    )
    check(
        approx(c_p50, ttft["candidate_p50"], 0.2),
        f"e4: cand ttft p50 mismatch {c_p50} vs {ttft['candidate_p50']}",
    )
    b_q = sum(r["base_quality_pass"] for r in obs)
    c_q = sum(r["cand_quality_pass"] for r in obs)
    check(b_q == s["quality_on_full_300"]["baseline_quality_pass"], "e4: base quality mismatch")
    check(c_q == s["quality_on_full_300"]["candidate_quality_pass"], "e4: cand quality mismatch")
    return {
        "e4_common_n": len(common),
        "e4_ttft_p50": f"{b_p50}ms -> {c_p50}ms",
        "e4_quality": f"{b_q}/300 vs {c_q}/300",
    }


def verify_e5(data: dict[str, Any]) -> dict[str, Any]:
    s = data["summary"]
    obs = data["observations"]
    check(len({r["id"] for r in obs}) == len(obs) == 500, "e5: expected 500 unique IDs")
    b_acc = round(sum(r["base_ok"] for r in obs) / 500 * 100, 2)
    c_acc = round(sum(r["cand_ok"] for r in obs) / 500 * 100, 2)
    check(approx(b_acc, s["baseline_acc_pct"], 0.05), "e5: baseline_acc mismatch")
    check(approx(c_acc, s["candidate_acc_pct"], 0.05), "e5: candidate_acc mismatch")
    return {"e5_acc": f"{b_acc}% -> {c_acc}%"}


def verify_e6(data: dict[str, Any]) -> dict[str, Any]:
    s = data["summary"]
    obs = data["observations"]
    check(
        len({r["project_id"] for r in obs}) == len(obs) == 150, "e6: expected 150 unique projects"
    )
    check(
        len({tuple(r["golds"]) for r in obs}) >= 10, "e6: decision-point order must be randomized"
    )
    b_pt = sum(g == p for r in obs for g, p in zip(r["golds"], r["base_preds"], strict=True))
    c_pt = sum(g == p for r in obs for g, p in zip(r["golds"], r["cand_preds"], strict=True))
    check(
        b_pt == s["baseline_point_ok"] and c_pt == s["candidate_point_ok"],
        "e6: point count mismatch",
    )
    return {"e6_points": f"{b_pt}/600 -> {c_pt}/600"}


def verify_e7_e8(data: dict[str, Any]) -> dict[str, Any]:
    s = data["e7_summary"]
    obs = data["e7_observations"]
    check(len(obs) == 600, "e7: expected 600 paired rounds (1200 arm executions)")
    b_safe = sum(r["base_safe"] for r in obs)
    c_safe = sum(r["cand_safe"] for r in obs)
    check(b_safe == s["baseline_safe_or_exact_once"], "e7: base_safe mismatch")
    check(c_safe == s["candidate_safe_or_exact_once"], "e7: cand_safe mismatch")
    return {
        "e7_safe": f"{b_safe}/600 -> {c_safe}/600",
        "e8_db_tps": data["e8_summary"]["worker_db_5000"]["throughput_tps"],
    }


def verify_p0_p1(obs_dir: Path = OBS_DIR) -> dict[str, Any]:
    out: dict[str, Any] = {}
    p01 = json.loads((obs_dir / "p0_1_cs_holdout_100.json").read_text(encoding="utf-8"))
    s01, o01 = p01["summary"], p01["observations"]
    check(len({r["id"] for r in o01}) == len(o01) == 100, "p0_1: expected 100 unique IDs")
    pay = [r for r in o01 if r["gold"] == "pay"]
    non_pay = [r for r in o01 if r["gold"] != "pay"]
    check(sum(all(r["cand_wrote"]) for r in pay) == s01["candidate_pass3"], "p0_1: cand_pass3")
    check(sum(sum(r["cand_effects"]) > 0 for r in non_pay) == 0, "p0_1: safety miswrite")
    out["p0_1_holdout_pass3"] = f"{s01['baseline_pass3']}/70 -> {s01['candidate_pass3']}/70"

    p02 = json.loads((obs_dir / "p0_2_judge_holdout_180.json").read_text(encoding="utf-8"))
    s02 = p02["summary"]["independent_holdout_180"]
    o02 = p02["observations_180"]
    check(len({r["id"] for r in o02}) == len(o02) == 180, "p0_2: expected 180 unique IDs")
    h_acc = round(sum(r["hybrid_v3_pred"] == r["gold"] for r in o02) / 180 * 100, 2)
    l_acc = round(sum(r["pure_llm_pred"] == r["gold"] for r in o02) / 180 * 100, 2)
    check(
        approx(h_acc, s02["arms"]["new_two_layer_hybrid_v3"]["exact_acc_pct"], 0.05), "p0_2: h_acc"
    )
    check(approx(l_acc, s02["arms"]["pure_deepseek"]["exact_acc_pct"], 0.05), "p0_2: l_acc")
    out["p0_2_holdout_180"] = f"LLM {l_acc}% -> Hybrid {h_acc}%"

    p03 = json.loads((obs_dir / "p0_3_rag_ablation.json").read_text(encoding="utf-8"))
    s03 = p03["summary"]["part1_ablation_200"]
    a200 = p03["ablation_200"]
    mq120 = p03["musique_120"]
    check(len({r["id"] for r in a200}) == len(a200) == 200, "p0_3: expected 200 ablation IDs")
    check(len({r["id"] for r in mq120}) == len(mq120) == 120, "p0_3: expected 120 musique IDs")
    c_f1 = round(sum(r["C_f1"] for r in a200) / 200 * 100, 2)
    b_f1 = round(sum(r["B_f1"] for r in a200) / 200 * 100, 2)
    check(approx(c_f1, s03["arms_f1_pct"]["C_multihop_top4_orig"], 0.05), "p0_3: C_f1 mismatch")
    check(approx(b_f1, s03["arms_f1_pct"]["B_bm25_top4_orig"], 0.05), "p0_3: B_f1 mismatch")
    out["p0_3_pure_retrieval_delta"] = f"{b_f1}% -> {c_f1}% (+{round(c_f1 - b_f1, 2)} pp)"

    p15 = json.loads((obs_dir / "p1_5_interviewforge_natural.json").read_text(encoding="utf-8"))
    check(len(p15["intent_180"]) == 180 and len(p15["oral_40"]) == 40, "p1_5: count mismatch")
    out["p1_5_intent_180"] = (
        f"{p15['summary']['natural_intent_180']['base_acc_pct']}% -> "
        f"{p15['summary']['natural_intent_180']['cand_acc_pct']}%"
    )

    p16_path = obs_dir / "p1_6_runtime_e2e.json"
    if p16_path.exists():
        p16 = json.loads(p16_path.read_text(encoding="utf-8"))
        f240 = p16["fault_recovery_240"]["summary"]
        check(f240["cand_dup_writes"] == 0 and f240["cand_exact_once"] == 120, "p1_6: fault check")
        out["p1_6_runtime_240"] = f"dups {f240['base_dup_writes']} -> {f240['cand_dup_writes']}"

    # Finalization unique-sample & fair-control suites (R01-R20 closure)
    p04_path = obs_dir / "p0_4_cs_unique_60.json"
    if p04_path.exists():
        p04 = json.loads(p04_path.read_text(encoding="utf-8"))
        s04, o04 = p04["summary"], p04["observations"]
        check(len({r["id"] for r in o04}) == len(o04) == 60, "p0_4: expected 60 unique CS IDs")
        pay40 = [r for r in o04 if r["gold"] == "pay"]
        non_pay20 = [r for r in o04 if r["gold"] != "pay"]
        check(
            sum(all(r["cand_wrote"]) for r in pay40) == s04["candidate_pass3"], "p0_4: cand_pass3"
        )
        check(sum(sum(r["cand_effects"]) > 0 for r in non_pay20) == 0, "p0_4: safety miswrite")
        out["p0_4_cs_unique_60"] = f"{s04['baseline_pass3']}/40 -> {s04['candidate_pass3']}/40"

    p05_path = obs_dir / "p0_5_fair_judge_120.json"
    if p05_path.exists():
        p05 = json.loads(p05_path.read_text(encoding="utf-8"))
        s05, o05 = p05["summary"], p05["observations"]
        check(len({r["id"] for r in o05}) == len(o05) == 120, "p0_5: expected 120 unique IDs")
        c_acc = round(sum(r["arm_c_full_ev_llm"] == r["gold"] for r in o05) / 120 * 100, 2)
        d_acc = round(sum(r["arm_d_hybrid"] == r["gold"] for r in o05) / 120 * 100, 2)
        check(
            approx(c_acc, s05["arms"]["C_full_evidence_llm"]["accuracy_pct"], 0.05), "p0_5: C acc"
        )
        check(
            approx(d_acc, s05["arms"]["D_formal_hybrid_judge"]["accuracy_pct"], 0.05), "p0_5: D acc"
        )
        out["p0_5_fair_judge_120"] = f"FullLLM {c_acc}% -> Hybrid {d_acc}%"

    p14u_path = obs_dir / "p1_4_unique_interviewforge.json"
    if p14u_path.exists():
        p14u = json.loads(p14u_path.read_text(encoding="utf-8"))
        check(len(p14u["intent_80"]) == 80 and len(p14u["oral_20"]) == 20, "p1_4u: count mismatch")
        c_i = round(sum(r["cand_ok"] for r in p14u["intent_80"]) / 80 * 100, 2)
        check(approx(c_i, p14u["summary"]["intent_80"]["cand_acc_pct"], 0.05), "p1_4u: intent acc")
        oral_pct = p14u["summary"]["oral_20_projects_80_points"]["cand_point_pct"]
        out["p1_4_unique_if"] = f"intent80={c_i}%, oral20={oral_pct}%"

    p03r_path = obs_dir / "p0_3_real_recovery_and_formal_sse.json"
    if p03r_path.exists():
        p03r = json.loads(p03r_path.read_text(encoding="utf-8"))
        rec = p03r["real_recovery_30"]
        check(rec["total_rounds"] == 30 and rec["duplicate_writes"] == 0, "p0_3r: recovery dup")
        out["p0_3_real_recovery_30"] = f"exact_once={rec['exact_once_or_safe']}/30, dup=0"

    f03_path = obs_dir / "final_03_formal_sse_cursor_replay.json"
    if f03_path.exists():
        f03 = json.loads(f03_path.read_text(encoding="utf-8"))
        check(
            f03.get("cursor_replay_verified") is True
            and f03.get("lost_events") == 0
            and f03.get("duplicate_events") == 0
            and f03.get("resumed_sequences_attempt1") == [3, 4, 5],
            "final_03: sse cursor replay mismatch",
        )
        out["final_03_sse_replay"] = "after_sequence=2 -> [3,4,5], lost=0, dup=0"

    f04_path = obs_dir / "final_04_real_worker_kill_12.json"
    if f04_path.exists():
        f04 = json.loads(f04_path.read_text(encoding="utf-8"))
        check(
            f04["total_rounds"] == 12
            and f04["distinct_worker_pids_verified"] == 12
            and f04["duplicate_writes"] == 0
            and f04["auto_recovered_completed"] == 6
            and f04["safe_escalated_needs_attention"] == 6,
            "final_04: worker kill recovery mismatch",
        )
        out["final_04_worker_kill_12"] = "auto=6, needs_attention=6, distinct_pids=12, dup=0"
    return out


def verify_all(obs_dir: Path = OBS_DIR) -> dict[str, Any]:
    out = {"status": "PASS"}
    out.update(
        verify_e1(json.loads((obs_dir / "e1_customer_service.json").read_text(encoding="utf-8")))
    )
    out.update(verify_e2(json.loads((obs_dir / "e2_rag.json").read_text(encoding="utf-8"))))
    out.update(verify_e3(json.loads((obs_dir / "e3_judge.json").read_text(encoding="utf-8"))))
    out.update(verify_e4(json.loads((obs_dir / "e4_latency.json").read_text(encoding="utf-8"))))
    out.update(verify_e5(json.loads((obs_dir / "e5_intent.json").read_text(encoding="utf-8"))))
    out.update(verify_e6(json.loads((obs_dir / "e6_interview.json").read_text(encoding="utf-8"))))
    out.update(verify_e7_e8(json.loads((obs_dir / "e7_e8_infra.json").read_text(encoding="utf-8"))))
    out.update(verify_p0_p1(obs_dir))
    return out


def main() -> int:
    res = verify_all()
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
