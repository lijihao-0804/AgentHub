"""E4 4-hop funnel diagnostic from the frozen MuSiQue candidate pool (free)."""

from __future__ import annotations

import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
POOL = (ROOT / "benchmarks" / "public_rag" / "results" / "consumer-rag-20261023"
        / "confirmation-candidates-1" / "run.jsonl")
OUT = ROOT / "docs" / "reviews" / "evidence" / "exp-e4" / "funnel_4hop.json"
FIELDS = ("best_evidence_recall", "complete_evidence_set", "evidence_precision",
          "full_text_evidence_recall", "selected_paragraphs")


def main() -> dict:
    rows = [json.loads(x) for x in POOL.read_text(encoding="utf-8").splitlines() if x]
    by_hop = {}
    for hop in (2, 3, 4):
        sub = [r for r in rows if r["hops"] == hop]
        by_hop[str(hop)] = {"n": len(sub), "arms": {}}
        for arm in ("plain_small", "heading_fill"):
            by_hop[str(hop)]["arms"][arm] = {
                f: round(sum(r["arms"][arm][f] for r in sub) / len(sub), 4) for f in FIELDS
            }
    out = {"source": str(POOL.relative_to(ROOT)).replace("\\", "/"),
           "by_hop": by_hop,
           "caveat": "candidate-pool diagnostic only: no raw-corpus stage; "
                     "best_evidence_recall is the best recall observed on the candidate budget"}
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps(out, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return out


if __name__ == "__main__":
    print(json.dumps(main(), ensure_ascii=False, indent=2))
