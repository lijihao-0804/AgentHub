"""Run the E2 Stage-1 3,000-run deterministic simulation and write evidence."""

from __future__ import annotations

import json
from pathlib import Path

from benchmarks.experiments.e2_fault_recovery.stage1_simulator import build_runs, summarise

ROOT = Path(__file__).resolve().parents[3]
EVIDENCE = ROOT / "docs" / "reviews" / "evidence" / "exp-e2"


def main() -> dict:
    runs = build_runs()
    summary = summarise(runs)
    EVIDENCE.mkdir(parents=True, exist_ok=True)
    (EVIDENCE / "stage1_summary.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    (EVIDENCE / "stage1_runs.json").write_text(
        json.dumps(runs, ensure_ascii=False) + "\n", encoding="utf-8"
    )
    return summary


if __name__ == "__main__":
    s = main()
    print(json.dumps(s["by_strategy"], ensure_ascii=False, indent=2))
    print("total", s["total_runs"])
