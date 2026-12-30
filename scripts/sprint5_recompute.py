"""Deterministic recompute verifier for docs/reviews/night-1228/sprint5-results.json.

Run with:
  .venv/Scripts/python.exe -B -X utf8 -m scripts.sprint5_recompute
"""

from __future__ import annotations

import json
from pathlib import Path

RESULTS_PATH = Path(__file__).resolve().parents[1] / "docs/reviews/night-1228/sprint5-results.json"


def approx(a: float, b: float, tol: float = 0.02) -> bool:
    return abs(a - b) <= tol


def main() -> None:
    data = json.loads(RESULTS_PATH.read_text(encoding="utf-8"))

    # 1. Ledger reconciliation arithmetic
    led = data["ledger_reconciliation"]
    new_m = round(sum(w["metered_cny"] for w in led["new_windows"].values()), 6)
    new_a = round(sum(w["active_bound_cny"] for w in led["new_windows"].values()), 6)
    new_ac = sum(w["active_rows"] for w in led["new_windows"].values())
    assert approx(new_m, led["new_metered_total_cny"], 1e-6)
    assert approx(new_a, led["new_active_total_cny"], 1e-6)
    assert new_ac == led["new_active_count"]
    exposure = round(
        led["historical_metered_cny"] + led["historical_pending_cny"] + new_m + new_a, 6
    )
    assert approx(exposure, led["conservative_local_exposure_cny"], 1e-6)
    assert approx(led["budget_ceiling_cny"] - exposure, led["arithmetic_diff_from_50_cny"], 1e-6)

    # 2. Customer Service 180 paired
    cs = data["customer_service"]["unseen_180_paired"]
    delta_pp = round(
        (cs["candidate_pass3"] - cs["baseline_pass3"]) / cs["eligible_scenarios"] * 100, 2
    )
    assert approx(delta_pp, cs["paired_delta_pp"])
    ub60 = round(1 - 0.05 ** (1 / cs["forbidden_scenarios"]), 4)
    assert approx(ub60, cs["forbidden_95_upper_bound"], 0.0005)
    assert sum(cs["discordant"].values()) == cs["eligible_scenarios"]

    # 3. Unexposed 120-story-family Judge
    ju = data["evidence_judge"]["unexposed_story_families_360"]
    acc_delta = round(
        (ju["candidate_exact_3class"] - ju["baseline_exact_3class"]) / ju["trials"] * 100, 2
    )
    assert approx(acc_delta, ju["story_clustered_acc_delta_pp"])
    fp_base = ju["baseline_fail_to_pass"] + ju["baseline_unknown_to_pass"]
    fp_cand = ju["candidate_fail_to_pass"] + ju["candidate_unknown_to_pass"]
    fp_red = round((fp_base - fp_cand) / (ju["stories"] * 2) * 100, 2)
    assert approx(fp_red, ju["story_clustered_false_pass_reduction_pp"])
    assert (
        ju["stories_cand_better"] + ju["stories_base_better"] + ju["stories_tied"]
        == ju["stories"]
    )

    # 4. Public RAG 240 + 60 deleted-evidence
    rm = data["public_rag"]["main_240"]
    rd = data["public_rag"]["deleted_evidence_60"]
    assert rm["hotpotqa_n"] + rm["twowiki_n"] == rm["total_n"]
    assert approx(
        rm["prompt_only_macro_f1"] - rm["baseline_macro_f1"],
        rm["prompt_vs_baseline_f1_delta_pp"],
    )
    assert approx(
        rm["prompt_plus_offline_grounding_macro_f1"] - rm["prompt_only_macro_f1"],
        rm["grounding_vs_prompt_f1_delta_pp"],
    )
    joint_diff = rm["prompt_plus_offline_grounding_joint_em_cit"] - rm["prompt_only_joint_em_cit"]
    assert joint_diff == rm["grounding_vs_prompt_joint_delta"]
    del_delta = round(
        (
            rd["prompt_plus_offline_grounding_correct_abstain"]
            - rd["prompt_only_correct_abstain"]
        )
        / rd["n"]
        * 100,
        2,
    )
    assert approx(del_delta, rd["grounding_vs_prompt_abstain_delta_pp"])

    # 5. Public HTTPS/SSE 3 denominators
    pub = data["latency_and_m1"]["public_https_sse_60"]
    first_sum = pub["first_attempt_ok"] + pub["first_attempt_429"] + pub["first_attempt_422"]
    assert first_sum == pub["first_attempt_total"]
    assert len(pub["synthetic_account_ids_deactivated"]) == 6
    assert pub["synthetic_active_sessions"] == 0

    # 6. PostgreSQL 60-round upper bound
    pg = data["postgresql_recovery"]["simplified_sql_control_60"]
    ub30 = round(1 - 0.05 ** (1 / pg["rounds_per_arm"]), 4)
    assert approx(ub30, pg["candidate_95_zero_dup_upper_bound"], 0.0005)

    first_ok = f"{pub['first_attempt_ok']}/{pub['first_attempt_total']}"
    final_ok = f"{pub['final_question_ok']}/{pub['final_question_total']}"
    print(
        json.dumps(
            {
                "status": "PASS",
                "checked_groups": 6,
                "conservative_local_exposure_cny": exposure,
                "cs_pass3_delta_pp": delta_pp,
                "judge_unexposed_360_acc_delta_pp": acc_delta,
                "rag_240_prompt_f1_delta_pp": rm["prompt_vs_baseline_f1_delta_pp"],
                "rag_60_grounding_abstain_delta_pp": del_delta,
                "public_https_first_ok": first_ok,
                "public_https_final_ok": final_ok,
            },
            ensure_ascii=False,
            indent=2,
        )
    )


if __name__ == "__main__":
    main()
