"""Zero-cost diagnosis and frozen-scope helpers for interactive-v3.1."""

from __future__ import annotations

import argparse
import hashlib
import json
from collections import Counter
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[3]
DEFAULT_REFERENCE = ROOT / "docs/reviews/evidence/exp-e15/native_v21_blind_replay.json"
DEFAULT_E3_RESCORE = ROOT / "docs/reviews/evidence/exp-e3/oracle_v3_rescore.json"
DEFAULT_TRIALS = ROOT / "docs/reviews/evidence/exp-e16/trials.json"


def _read(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def diagnose_false_positives(
    reference: dict[str, Any],
    trials: dict[str, Any],
    e3_rescore: dict[str, Any],
) -> dict[str, Any]:
    """Join Wave 4 v3 predictions to persisted Oracle V3 references by result ID."""
    rows = reference.get("rows")
    trial_rows = trials.get("rows")
    if not isinstance(rows, list) or not isinstance(trial_rows, list):
        raise ValueError("PERSISTED_REFERENCE_ROWS_MISSING")
    reference_by_id = {str(row["case_result_id"]): row for row in rows}
    trials_by_id = {str(row["case_result_id"]): row for row in trial_rows}
    if len(reference_by_id) != len(rows) or len(trials_by_id) != len(trial_rows):
        raise ValueError("DUPLICATE_PERSISTED_CASE_RESULT_ID")
    if reference_by_id.keys() != trials_by_id.keys():
        raise ValueError("WAVE4_V3_TRIAL_REFERENCE_COVERAGE_MISMATCH")
    e3_ids = {
        str(row["case_result_id"])
        for cohort in (e3_rescore.get("cohorts") or {}).values()
        for row in cohort.get("changed_case_aggregates", [])
        if row.get("case_result_id")
    }
    v3_fp_ids = {
        case_id
        for case_id, row in reference_by_id.items()
        if row.get("reference_label") == "FAIL" and trials_by_id[case_id].get("verdict") == "PASS"
    }
    v21_fp_ids = {
        case_id
        for case_id, row in reference_by_id.items()
        if row.get("reference_label") == "FAIL" and row.get("pred_v2_1") == "PASS"
    }
    if len(v3_fp_ids) != 17:
        raise ValueError(f"EXPECTED_17_WAVE4_V3_FALSE_POSITIVES_GOT_{len(v3_fp_ids)}")
    if v3_fp_ids != v21_fp_ids:
        raise ValueError("WAVE4_V3_FP_IDENTITIES_DIFFER_FROM_V2_1")
    selected = [reference_by_id[case_id] for case_id in sorted(v3_fp_ids)]
    details = []
    for row in selected:
        reasons = sorted(set(str(code) for code in row.get("reference_reason_codes", [])))
        details.append(
            {
                "case_result_id": str(row["case_result_id"]),
                "scenario_id": row.get("scenario_id"),
                "cohort": row.get("cohort"),
                "oracle_v3_reason_codes": reasons,
                "in_persisted_e3_oracle_v3_transition_rows": str(row["case_result_id"]) in e3_ids,
            }
        )
    reason_counts = Counter(code for row in details for code in row["oracle_v3_reason_codes"])
    return {
        "schema": "wave5-task2-zero-cost-fp-diagnosis-v1",
        "status": "DIAGNOSED",
        "model_calls": 0,
        "model_cost_cny": "0",
        "prediction_source": "persisted Wave 4 v3 judgments in exp-e16/trials.json",
        "reference_source": "frozen persisted Oracle V3 labels in native_v21_blind_replay.json",
        "e3_transition_source": "oracle_v3_rescore.json",
        "false_positive_count": len(details),
        "wave4_v3_fp_identity_equals_v2_1": True,
        "wave4_v3_fp_identities": sorted(v3_fp_ids),
        "v2_1_fp_identity_count": len(v21_fp_ids),
        "v3_minus_v2_1_fp_identity_ids": [],
        "e3_transition_id_overlap_count": sum(
            row["in_persisted_e3_oracle_v3_transition_rows"] for row in details
        ),
        "reason_code_counts": dict(sorted(reason_counts.items())),
        "tracks": details,
    }


def sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "command", choices=("diagnose", "freeze-tracks"), nargs="?", default="diagnose"
    )
    parser.add_argument("--reference", type=Path, default=DEFAULT_REFERENCE)
    parser.add_argument("--e3-rescore", type=Path, default=DEFAULT_E3_RESCORE)
    parser.add_argument("--trials", type=Path, default=DEFAULT_TRIALS)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if args.command == "freeze-tracks":
        from benchmarks.experiments.e1_evaluator_accuracy.p1_09_interactive_v31_runner import (
            build_fresh_track_manifest,
        )

        manifest, protocol = build_fresh_track_manifest()
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(
            json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        protocol_path = args.output.with_name("v31_protocol.json")
        protocol_path.write_text(
            json.dumps(protocol, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        print(
            json.dumps(
                {
                    "status": manifest["status"],
                    "n_rows": manifest["n_rows"],
                    "manifest_sha256": manifest["manifest_sha256"],
                    "eligible_counts": manifest["eligible_counts"],
                    "selected": manifest["selected"],
                    "overlap_audit_by_prior_scope": manifest["overlap_audit_by_prior_scope"],
                },
                ensure_ascii=False,
            )
        )
        return
    result = diagnose_false_positives(
        _read(args.reference), _read(args.trials), _read(args.e3_rescore)
    )
    result["input_sha256"] = {
        "reference": sha256_file(args.reference),
        "wave4_v3_trials": sha256_file(args.trials),
        "e3_rescore": sha256_file(args.e3_rescore),
    }
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(
        json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    print(json.dumps({k: v for k, v in result.items() if k != "tracks"}, ensure_ascii=False))


if __name__ == "__main__":
    main()
