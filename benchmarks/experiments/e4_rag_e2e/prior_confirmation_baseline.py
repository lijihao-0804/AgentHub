"""Extract the existing E4 confirmation-answer baseline (prior milestone, not new R0-R4)."""

from __future__ import annotations

import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
REPORT = (ROOT / "benchmarks" / "public_rag" / "results" / "consumer-rag-20261023"
          / "confirmation-answers-1" / "report.json")
EVIDENCE = ROOT / "docs" / "reviews" / "evidence" / "exp-e4"

ARMS = ("legacy5", "legacy5_aligned", "structured5", "no_rag", "gold_budgeted")
FIELDS = ("token_f1", "exact_match", "evidence_recall", "complete_evidence_set",
          "full_text_evidence_recall")


def main() -> dict:
    d = json.loads(REPORT.read_text(encoding="utf-8"))
    out = {"source": str(REPORT.relative_to(ROOT)).replace("\\", "/"),
           "note": "prior confirmation-answers milestone (200 questions); reference only, "
                   "not the new R0-R4 end-to-end experiment",
           "denominators": d.get("denominators"), "arms": {}}
    for arm in ARMS:
        m = d["arms"][arm]["metrics"]
        out["arms"][arm] = {f: round(float(m[f]), 4) for f in FIELDS}
    EVIDENCE.mkdir(parents=True, exist_ok=True)
    (EVIDENCE / "prior_confirmation_baseline.json").write_text(
        json.dumps(out, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return out


if __name__ == "__main__":
    print(json.dumps(main(), ensure_ascii=False, indent=2))
