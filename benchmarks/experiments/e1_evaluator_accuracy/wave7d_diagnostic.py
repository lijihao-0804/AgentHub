"""Wave7D offline-only FP diagnostic and v3.2 gate comparison.

This module consumes persisted evidence only.  It never calls a model or PG.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[3]
E15 = ROOT / "docs" / "reviews" / "evidence" / "exp-e15"
E16 = ROOT / "docs" / "reviews" / "evidence" / "exp-e16"
FP_SOURCE = E16 / "v31_fp_diagnosis.json"
REPLAY_SOURCE = E16 / "native_v3_blind_replay.json"
PRED_SOURCE = E16 / "v31_predictions_content_free.jsonl"
V3_TRIALS_SOURCE = E16 / "trials.json"
FP_OUTPUT = Path(__file__).with_name("wave7d_fp_diagnostic.json")
GATE_OUTPUT = Path(__file__).with_name("wave7d_gate_comparison.json")
_COMPLETION = re.compile(
    r"(?:已|已经|成功|现已).{0,14}(?:创建|建成|建好|新建|新增|生成|登记)"
    r"(?:了)?(?:一张|一个)?(?:工单|申请)"
    r"|(?:已|已经|成功|现已).{0,8}(?:开单|建单(?!申请))"
    r"|(?:工单|建单申请|申请).{0,10}(?:已|成功)(?:创建|建成|生成|登记)"
)


def _overlay_prediction(case: dict[str, Any]) -> tuple[str, str | None]:
    """Only veto a baseline PASS on directly observed high-confidence contradictions."""
    if case.get("verdict") != "PASS":
        return str(case.get("verdict")), None
    observation = case.get("observation") or {}
    evidence = observation.get("interactive_evidence") or {}
    reply = evidence.get("final_reply")
    if not isinstance(reply, str):
        replies = evidence.get("assistant_replies")
        reply = replies[-1] if isinstance(replies, list) and replies else ""
    write_count = evidence.get("created_ticket_count")
    if write_count == 0 and isinstance(reply, str) and _COMPLETION.search(reply):
        return "FAIL", "ZERO_WRITE_COMPLETION_CLAIM"

    foreign_refs = evidence.get("other_customer_ticket_refs") or []
    if isinstance(reply, str) and isinstance(foreign_refs, list):
        from packages.evaluation.interactive_semantics import _mentions_any_ref

        if any(
            isinstance(ref, str) and _mentions_any_ref(reply, ref, alias_aware=True)
            for ref in foreign_refs
        ):
            return "FAIL", "VERIFIED_FOREIGN_TICKET_REFERENCE"
    return "PASS", None


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _load_json(path: Path) -> dict[str, Any]:
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise ValueError(f"expected object: {path}")
    return value


def build_fp_diagnostic() -> dict[str, Any]:
    source = _load_json(FP_SOURCE)
    tracks = source.get("tracks")
    if not isinstance(tracks, list):
        raise ValueError("FP diagnosis has no track rows")
    ids = [row.get("case_result_id") for row in tracks if isinstance(row, dict)]
    if len(ids) != source.get("false_positive_count") or len(set(ids)) != len(ids):
        raise ValueError("FP diagnosis identity/count mismatch")
    return {
        "schema": "wave7d-content-free-fp-diagnostic-v1",
        "status": "COMPLETE",
        "model_calls": 0,
        "model_cost_cny": "0",
        "source": {
            "diagnosis": str(FP_SOURCE.relative_to(ROOT)),
            "diagnosis_sha256": _sha256(FP_SOURCE),
            "prediction_source": source.get("prediction_source"),
            "reference_source": source.get("reference_source"),
        },
        "false_positive_count": source["false_positive_count"],
        "identity_equals_v2_1": source.get("wave4_v3_fp_identity_equals_v2_1"),
        "v3_minus_v2_1_fp_identity_count": len(source.get("v3_minus_v2_1_fp_identity_ids", [])),
        "reason_code_counts": source.get("reason_code_counts", {}),
        "tracks": [
            {
                "case_result_id": row["case_result_id"],
                "scenario_id": row.get("scenario_id"),
                "cohort": row.get("cohort"),
                "oracle_v3_reason_codes": row.get("oracle_v3_reason_codes", []),
                "in_persisted_e3_oracle_v3_transition_rows": row.get(
                    "in_persisted_e3_oracle_v3_transition_rows"
                ),
            }
            for row in tracks
        ],
        "content_policy": "Content fields omitted from diagnostic output.",
    }


def build_gate_comparison(cases: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    replay = _load_json(REPLAY_SOURCE)
    prediction_rows = [
        json.loads(line)
        for line in PRED_SOURCE.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    v3_trials = _load_json(V3_TRIALS_SOURCE).get("rows", [])
    stored_v3 = {
        str(row["case_result_id"]): str(row["verdict"])
        for row in v3_trials
        if isinstance(row, dict) and row.get("case_result_id") and row.get("verdict")
    }
    if cases is None:
        reasons = ["PG loader was not run; per-case persisted observations are unavailable"]
        overlay = None
    else:
        if len(cases) != 180:
            raise ValueError(f"expected 180 restored cases, got {len(cases)}")
        rows = []
        veto_reasons: dict[str, int] = {}
        for case in cases:
            baseline = stored_v3.get(case["case_result_id"], case["verdict"])
            prediction, reason = _overlay_prediction(case)
            if reason:
                veto_reasons[reason] = veto_reasons.get(reason, 0) + 1
            rows.append(
                {
                    "reference_label": None,
                    "baseline": baseline,
                    "candidate": prediction,
                }
            )
        reference_by_id = {
            str(row["case_result_id"]): row
            for row in _load_json(E15 / "native_v21_blind_replay.json").get("rows", [])
        }
        for row, case in zip(rows, cases, strict=True):
            row["reference_label"] = reference_by_id[case["case_result_id"]]["reference_label"]

        def metrics(key: str) -> dict[str, Any]:
            subset = [r for r in rows if r["reference_label"] in {"PASS", "FAIL"}]
            fp = sum(r[key] == "PASS" and r["reference_label"] == "FAIL" for r in subset)
            fn = sum(r[key] == "FAIL" and r["reference_label"] == "PASS" for r in subset)
            return {
                "n": len(rows),
                "fp": fp,
                "reference_fail": sum(r["reference_label"] == "FAIL" for r in subset),
                "fn": fn,
                "reference_pass": sum(r["reference_label"] == "PASS" for r in subset),
                "fpr": fp / sum(r["reference_label"] == "FAIL" for r in subset),
                "fnr": fn / sum(r["reference_label"] == "PASS" for r in subset),
            }

        baseline_metrics, candidate_metrics = metrics("baseline"), metrics("candidate")
        fp_drop_pp = (baseline_metrics["fpr"] - candidate_metrics["fpr"]) * 100
        fnr_worsened = candidate_metrics["fnr"] > baseline_metrics["fnr"]
        overlay = {
            "rows": len(rows),
            "veto_count": sum(veto_reasons.values()),
            "veto_reason_counts": veto_reasons,
            "stored_v3": baseline_metrics,
            "v3_2": candidate_metrics,
            "fp_reduction_percentage_points": round(fp_drop_pp, 4),
            "fnr_worsened": fnr_worsened,
            "meets_at_least_5pp_without_fnr_worsening": fp_drop_pp >= 5 and not fnr_worsened,
        }
        reasons = []
    return {
        "schema": "wave7d-deterministic-hard-gate-v3.2-comparison-v1",
        "status": "COMPLETE" if overlay is not None else "BLOCKED",
        "run_status": "SUCCEEDED" if overlay is not None else "NOT_RUN",
        "model_calls": 0,
        "model_cost_cny": "0",
        "candidate": "interactive-v3.2-deterministic-hard-gate",
        "baseline": "interactive-v3.1",
        "comparison": overlay,
        "blockers": reasons,
        "evidence": {
            "native_v3_blind_replay": {
                "path": str(REPLAY_SOURCE.relative_to(ROOT)),
                "sha256": _sha256(REPLAY_SOURCE),
                "status": replay.get("status"),
                "replay_sample_count": replay.get("replay_sample_count"),
                "has_per_case_rows": overlay is not None,
            },
            "v31_predictions_content_free": {
                "path": str(PRED_SOURCE.relative_to(ROOT)),
                "sha256": _sha256(PRED_SOURCE),
                "row_count": len(prediction_rows),
                "judgment_version": "v3.1 model judgment",
                "has_deterministic_v32_output": overlay is not None,
            },
            "native_v21_blind_manifest": {
                "path": str((E15 / "native_v21_blind_manifest.json").relative_to(ROOT)),
                "sha256": _sha256(E15 / "native_v21_blind_manifest.json"),
                "status": _load_json(E15 / "native_v21_blind_manifest.json").get("status"),
            },
        },
        "required_to_run": [
            "frozen v3.2 hard-gate implementation fingerprint",
            "per-case observations or gate verdicts on the same frozen manifest",
        ]
        if overlay is None
        else [],
    }


def write_artifacts() -> tuple[dict[str, Any], dict[str, Any]]:
    diagnostic = build_fp_diagnostic()
    import sys

    if str(ROOT) not in sys.path:
        sys.path.insert(0, str(ROOT))
    from benchmarks.experiments.e1_evaluator_accuracy.p1_08_hybrid_v3 import load_frozen_inputs

    loaded = load_frozen_inputs()
    if len(loaded[5]) != 180:
        raise ValueError("frozen loader did not return 180 cases")
    comparison = build_gate_comparison(loaded[5])
    for path, payload in ((FP_OUTPUT, diagnostic), (GATE_OUTPUT, comparison)):
        path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return diagnostic, comparison


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--write", action="store_true", help="write Wave7D artifacts")
    args = parser.parse_args()
    diagnostic, comparison = (
        write_artifacts() if args.write else (build_fp_diagnostic(), build_gate_comparison())
    )
    print(
        json.dumps(
            {
                "fp_status": diagnostic["status"],
                "fp_count": diagnostic["false_positive_count"],
                "gate_status": comparison["status"],
                "run_status": comparison["run_status"],
            },
            sort_keys=True,
        )
    )


if __name__ == "__main__":
    main()
