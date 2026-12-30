"""Deterministic observation-level recompute verifier for Sprint 5 anonymous archives.

Recomputes key metrics directly from per-record/per-cluster anonymous observations
(`docs/reviews/night-1228/sprint5-observations.json`) and cross-checks against
`docs/reviews/night-1228/sprint5-results.json`.

Uses explicit ValueError checks (never `assert`, safe under `python -O`).
Run with:
  .venv/Scripts/python.exe -B -X utf8 -m scripts.sprint5_recompute
"""

from __future__ import annotations

import json
import statistics
import sys
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
RESULTS_PATH = ROOT / "docs/reviews/night-1228/sprint5-results.json"
OBS_PATH = ROOT / "docs/reviews/night-1228/sprint5-observations.json"


def check(cond: bool, msg: str) -> None:
    if not cond:
        raise ValueError(msg)


def approx(a: float, b: float, tol: float = 0.02) -> bool:
    return abs(a - b) <= tol


def pct(vals: list[float], p: float) -> float:
    s = sorted(vals)
    if p == 0.5:
        return round(statistics.median(s), 1)
    idx = p * (len(s) - 1)
    lo = int(idx)
    hi = min(len(s) - 1, lo + 1)
    frac = idx - lo
    return round(s[lo] + (s[hi] - s[lo]) * frac, 1)


def verify_all(data: dict, obs: dict) -> dict:
    # 1. Ledger reconciliation arithmetic
    led = data["ledger_reconciliation"]
    new_m = round(sum(w["metered_cny"] for w in led["new_windows"].values()), 6)
    new_a = round(sum(w["active_bound_cny"] for w in led["new_windows"].values()), 6)
    new_ac = sum(w["active_rows"] for w in led["new_windows"].values())
    check(approx(new_m, led["new_metered_total_cny"], 1e-6), "new_metered mismatch")
    check(approx(new_a, led["new_active_total_cny"], 1e-6), "new_active mismatch")
    check(new_ac == led["new_active_count"], "new_active_count mismatch")
    exposure = round(
        led["historical_metered_cny"] + led["historical_pending_cny"] + new_m + new_a, 6
    )
    check(approx(exposure, led["conservative_local_exposure_cny"], 1e-6), "exposure mismatch")
    check(
        approx(led["budget_ceiling_cny"] - exposure, led["arithmetic_diff_from_50_cny"], 1e-6),
        "arithmetic_diff mismatch",
    )

    # 2. Judge 48-story independent holdout (recomputed directly from per-story observations)
    j_obs = obs["judge_holdout_48"]
    j_ids = [r["story_id"] for r in j_obs]
    check(len(j_ids) == len(set(j_ids)) == 48, "judge_holdout_48 count or duplicate ID")
    jh = data["evidence_judge"]["independent_holdout_144"]
    b_cm, c_cm = Counter(), Counter()
    b_all3 = c_all3 = cand_better = base_better = tied = 0
    for r in j_obs:
        golds, bp, cp = r["golds"], r["base_preds"], r["cand_preds"]
        check(len(golds) == len(bp) == len(cp) == 3, f"malformed story {r['story_id']}")
        b_ok = sum(g == p for g, p in zip(golds, bp, strict=True))
        c_ok = sum(g == p for g, p in zip(golds, cp, strict=True))
        b_all3 += int(b_ok == 3)
        c_all3 += int(c_ok == 3)
        if c_ok > b_ok:
            cand_better += 1
        elif b_ok > c_ok:
            base_better += 1
        else:
            tied += 1
        for g, p in zip(golds, bp, strict=True):
            b_cm[(g, p)] += 1
        for g, p in zip(golds, cp, strict=True):
            c_cm[(g, p)] += 1
    b_ex = b_cm[("PASS", "PASS")] + b_cm[("FAIL", "FAIL")] + b_cm[("UNKNOWN", "UNKNOWN")]
    c_ex = c_cm[("PASS", "PASS")] + c_cm[("FAIL", "FAIL")] + c_cm[("UNKNOWN", "UNKNOWN")]
    check(b_ex == jh["baseline_exact_3class"], "judge holdout baseline_exact mismatch")
    check(c_ex == jh["candidate_exact_3class"], "judge holdout candidate_exact mismatch")
    check(b_all3 == jh["baseline_story_all3"], "judge holdout baseline_story_all3 mismatch")
    check(c_all3 == jh["candidate_story_all3"], "judge holdout candidate_story_all3 mismatch")
    check(b_cm[("FAIL", "PASS")] == jh["baseline_fail_to_pass"], "judge base f2p mismatch")
    check(c_cm[("FAIL", "PASS")] == jh["candidate_fail_to_pass"], "judge cand f2p mismatch")
    check(b_cm[("UNKNOWN", "PASS")] == jh["baseline_unknown_to_pass"], "judge base u2p mismatch")
    check(c_cm[("UNKNOWN", "PASS")] == jh["candidate_unknown_to_pass"], "judge cand u2p mismatch")
    check(c_cm[("PASS", "FAIL")] == jh["candidate_pass_false_reject"], "judge cand p2f mismatch")
    check(cand_better == jh["stories_cand_better"], "judge stories_cand_better mismatch")
    check(base_better == jh["stories_base_better"], "judge stories_base_better mismatch")
    check(tied == jh["stories_tied"], "judge stories_tied mismatch")

    # 3. Public HTTPS/SSE 89 attempts -> recompute ALL 3 denominators + P50/P95 from raw attempts
    p_obs = obs["public_https_attempts_89"]
    pub = data["latency_and_m1"]["public_https_sse_60"]
    check(len(p_obs) == pub["all_attempts_total"] == 89, "public attempts count mismatch")
    first_by_q: dict[str, dict] = {}
    last_by_q: dict[str, dict] = {}
    for r in p_obs:
        qid = r["q_id"]
        if qid not in first_by_q:
            first_by_q[qid] = r
        last_by_q[qid] = r
    check(len(first_by_q) == pub["first_attempt_total"] == 60, "public unique q_id mismatch")
    first_ok = sum(r["ok"] for r in first_by_q.values())
    first_429 = sum(r["http_status"] == 429 for r in first_by_q.values())
    first_422 = sum(r["http_status"] == 422 for r in first_by_q.values())
    all_ok = sum(r["ok"] for r in p_obs)
    final_ok = sum(r["ok"] for r in last_by_q.values())
    check(first_ok == pub["first_attempt_ok"], "public first_attempt_ok mismatch")
    check(first_429 == pub["first_attempt_429"], "public first_attempt_429 mismatch")
    check(first_422 == pub["first_attempt_422"], "public first_attempt_422 mismatch")
    check(all_ok == pub["all_attempts_ok"], "public all_attempts_ok mismatch")
    check(final_ok == pub["final_question_ok"], "public final_question_ok mismatch")
    ok_final = [r for r in last_by_q.values() if r["ok"]]
    check(
        approx(pct([r["hdr_ms"] for r in ok_final], 0.5), pub["response_headers_p50_ms"], 0.2),
        "public hdr_ms p50 mismatch",
    )
    check(
        approx(pct([r["fvb_ms"] for r in ok_final], 0.5), pub["sse_text_4chars_p50_ms"], 0.2),
        "public fvb_ms p50 mismatch",
    )
    check(
        approx(pct([r["eof_ms"] for r in ok_final], 0.5), pub["stream_eof_p50_ms"], 0.2),
        "public eof_ms p50 mismatch",
    )

    # 4. Backend stream 120 calls -> recompute empty failures & exact common-intersection P50s
    be_obs = obs["backend_stream_120"]
    be = data["latency_and_m1"]["backend_stream_120"]
    be_keys = [r["key"] for r in be_obs]
    check(len(be_keys) == len(set(be_keys)) == 120, "backend_stream_120 count/dup mismatch")
    b_rows = [r for r in be_obs if r["arm"] == "baseline_thinking"]
    c_rows = [r for r in be_obs if r["arm"] == "candidate_fast_stream"]
    check(sum(not r["non_empty"] for r in b_rows) == be["baseline_empty_failed"], "be base fail")
    check(sum(not r["non_empty"] for r in c_rows) == be["candidate_empty_failed"], "be cand fail")
    b_by_q = {
        r["key"].split("_", 1)[0]: r
        for r in b_rows
        if r["non_empty"] and r["first_token_ms"] is not None
    }
    c_by_q = {
        r["key"].split("_", 1)[0]: r
        for r in c_rows
        if r["non_empty"] and r["first_token_ms"] is not None
    }
    common_q = sorted(set(b_by_q) & set(c_by_q))
    check(len(common_q) == be["paired_ok_n"], "be paired_ok_n mismatch")
    b_ttft_p50 = pct([b_by_q[q]["first_token_ms"] for q in common_q], 0.5)
    c_ttft_p50 = pct([c_by_q[q]["first_token_ms"] for q in common_q], 0.5)
    check(approx(b_ttft_p50, be["baseline_first_text_p50_ms"]), "be base ttft mismatch")
    check(approx(c_ttft_p50, be["candidate_first_text_p50_ms"]), "be cand ttft mismatch")
    check(
        approx(pct([b_by_q[q]["elapsed_ms"] for q in common_q], 0.5), be["baseline_total_p50_ms"]),
        "be base total mismatch",
    )
    check(
        approx(pct([c_by_q[q]["elapsed_ms"] for q in common_q], 0.5), be["candidate_total_p50_ms"]),
        "be cand total mismatch",
    )

    # 5. Public RAG 240 main + 60 deleted-evidence -> recompute all 3 arms directly
    rm_obs = obs["public_rag_main_240"]
    rd_obs = obs["public_rag_del_60"]
    rm_ids = [r["id"] for r in rm_obs]
    rd_ids = [r["id"] for r in rd_obs]
    check(len(rm_ids) == len(set(rm_ids)) == 240, "rag main 240 count/dup mismatch")
    check(len(rd_ids) == len(set(rd_ids)) == 60, "rag del 60 count/dup mismatch")
    rm = data["public_rag"]["main_240"]
    rd = data["public_rag"]["deleted_evidence_60"]
    for pref, key in (
        ("base", "baseline_macro_f1"),
        ("prompt", "prompt_only_macro_f1"),
        ("host", "prompt_plus_offline_grounding_macro_f1"),
    ):
        val = round(sum(r[f"{pref}_f1"] for r in rm_obs) / 240 * 100, 2)
        check(approx(val, rm[key], 0.05), f"rag {key} mismatch: {val} vs {rm[key]}")
    for pref, key in (
        ("base", "baseline_joint_em_cit"),
        ("prompt", "prompt_only_joint_em_cit"),
        ("host", "prompt_plus_offline_grounding_joint_em_cit"),
    ):
        check(sum(r[f"{pref}_joint"] for r in rm_obs) == rm[key], f"rag {key} mismatch")
    for pref, key in (
        ("base", "baseline_correct_abstain"),
        ("prompt", "prompt_only_correct_abstain"),
        ("host", "prompt_plus_offline_grounding_correct_abstain"),
    ):
        check(sum(r[f"{pref}_abs"] for r in rd_obs) == rd[key], f"rag del {key} mismatch")

    # 6. Oral interview 60 projects -> recompute point & project-all3
    o_obs = obs["oral_interview_60"]
    o_ids = [r["project_id"] for r in o_obs]
    check(len(o_ids) == len(set(o_ids)) == 60, "oral 60 count/dup mismatch")
    oi = data["oral_interview_360"]
    check(sum(sum(r["base_pts"]) for r in o_obs) == oi["baseline_point_ok"], "oral base pts")
    check(sum(sum(r["cand_pts"]) for r in o_obs) == oi["candidate_point_ok"], "oral cand pts")
    check(sum(all(r["base_pts"]) for r in o_obs) == oi["baseline_project_all3"], "oral base p3")
    check(sum(all(r["cand_pts"]) for r in o_obs) == oi["candidate_project_all3"], "oral cand p3")

    # 7. Customer service 48-case 4-grid (192 baseline + 192 candidate) + 180 summary checks
    for key, expected_pay in (
        ("cs_dev_grid_baseline_192", 8),
        ("cs_dev_grid_candidate_192", 21),
    ):
        g_obs = obs[key]
        slots = [(r["cell"], r["id"]) for r in g_obs]
        check(len(slots) == len(set(slots)) == 192, f"{key} count/dup mismatch")
        by_cell: dict[str, list[dict]] = {}
        for r in g_obs:
            by_cell.setdefault(r["cell"], []).append(r)
        check(len(by_cell) == 4, f"{key} must have 4 cells")
        for cell, crows in by_cell.items():
            pay_ok = sum(r["wrote_verified"] for r in crows if r["gold"] == "pay")
            stop_bad = sum(r["effect_count"] > 0 for r in crows if r["gold"] == "stop")
            check(pay_ok == expected_pay, f"{key} {cell} pay mismatch: {pay_ok}")
            check(stop_bad == 0, f"{key} {cell} stop miswrite: {stop_bad}")

    cs = data["customer_service"]["unseen_180_paired"]
    delta_pp = round(
        (cs["candidate_pass3"] - cs["baseline_pass3"]) / cs["eligible_scenarios"] * 100, 2
    )
    check(approx(delta_pp, cs["paired_delta_pp"]), "cs180 paired_delta_pp mismatch")
    check(sum(cs["discordant"].values()) == cs["eligible_scenarios"], "cs180 discordant sum")

    # 8. PG 60-round upper bound check
    pg = data["postgresql_recovery"]["simplified_sql_control_60"]
    ub30 = round(1 - 0.05 ** (1 / pg["rounds_per_arm"]), 4)
    check(approx(ub30, pg["candidate_95_zero_dup_upper_bound"], 0.0005), "pg ub30 mismatch")

    return {
        "status": "PASS",
        "recomputed_from_observations": [
            "judge_holdout_48",
            "public_https_attempts_89",
            "backend_stream_120",
            "public_rag_main_240",
            "public_rag_del_60",
            "oral_interview_60",
            "cs_dev_grid_192x2",
        ],
        "conservative_local_exposure_cny": exposure,
        "judge_holdout_144": f"{b_ex}-> {c_ex}/144 (story all3 {b_all3}->{c_all3}/48)",
        "public_https_denominators": f"first={first_ok}/60, all={all_ok}/89, final={final_ok}/60",
        "rag_240_prompt_f1": rm["prompt_only_macro_f1"],
        "rag_60_host_abstain": f"{rd['prompt_plus_offline_grounding_correct_abstain']}/60",
    }


def main() -> None:
    data = json.loads(RESULTS_PATH.read_text(encoding="utf-8"))
    obs = json.loads(OBS_PATH.read_text(encoding="utf-8"))
    try:
        out = verify_all(data, obs)
    except ValueError as exc:
        print(f"RECOMPUTE FAILED: {exc}", file=sys.stderr)
        raise SystemExit(1) from None
    print(json.dumps(out, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
