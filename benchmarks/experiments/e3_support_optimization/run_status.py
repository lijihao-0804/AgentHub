"""Write the E3 evidence scaffold (manifest + honest not-run status)."""

from __future__ import annotations

import json
from pathlib import Path

from benchmarks.experiments.e3_support_optimization.manifest import build_manifest

ROOT = Path(__file__).resolve().parents[3]
EVIDENCE = ROOT / "docs" / "reviews" / "evidence" / "exp-e3"


def main() -> dict:
    EVIDENCE.mkdir(parents=True, exist_ok=True)
    manifest = build_manifest()
    (EVIDENCE / "experiment_manifest_1214.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    status = {
        "experiment": "e3-support-optimization",
        "stage": "E3a",
        "status": "not_run",
        "model": manifest["model"],
        "reason": (
            "E3a baseline (B0) and single-variable iterations need the full interactive "
            "support agent runtime with real Bailian calls (DEV-60 x 3 = 180 rounds). "
            "The E0/E1/E2 artefacts are ready but the interactive run harness has not been "
            "wired in this session; no numbers are fabricated."
        ),
        "ready": [
            "taxonomy.py (A01-A12, A11/A12 stripped)",
            "manifest.py (frozen config: model/temperature/prompt_hash/tool_schema_hash/"
            "evaluator_version/max_steps=15/repetitions=3)",
            "stats.py (Win/Loss/Tie, paired bootstrap, exact McNemar, pass^k)",
        ],
        "gates": {
            "E3a_budget_cny": 30,
            "E3b_budget_cny": 30,
            "E3b_holdout_total_budget_cny": 30,
            "safety_violations_must_equal": 0,
        },
    }
    recorded_status = EVIDENCE / "e3_status.json"
    if recorded_status.is_file():
        snapshot = json.loads(recorded_status.read_text(encoding="utf-8"))
        if snapshot.get("formal_1214"):
            status = snapshot
    (EVIDENCE / "e3_status_1214.json").write_text(
        json.dumps(status, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    return status


if __name__ == "__main__":
    print(json.dumps(main(), ensure_ascii=False, indent=2))
