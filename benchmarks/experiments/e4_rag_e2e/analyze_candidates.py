"""E4 baseline diagnostics from the frozen MuSiQue confirmation candidate pool (no LLM)."""

from __future__ import annotations

import argparse
import json
from collections import Counter
from pathlib import Path
from statistics import mean

ROOT = Path(__file__).resolve().parents[3]
POOL = (
    ROOT / "benchmarks" / "public_rag" / "results" / "consumer-rag-20261023"
    / "confirmation-candidates-1" / "run.jsonl"
)
EVIDENCE = ROOT / "docs" / "reviews" / "evidence" / "exp-e4"


def _avg(rows: list[dict], arm: str, key: str) -> float:
    vals = [r["arms"][arm][key] for r in rows if r["arms"].get(arm, {}).get("evaluable", True)]
    return round(sum(vals) / len(vals), 4) if vals else 0.0


def analyze(pool: Path = POOL) -> dict:
    rows = [json.loads(line) for line in pool.read_text(encoding="utf-8").splitlines() if line]
    out: dict = {
        "pool": str(pool.relative_to(ROOT)).replace("\\", "/"),
        "queries": len(rows),
        "groups": len({r["group_id"] for r in rows}),
        "answerable": dict(Counter(str(r.get("answerable")) for r in rows)),
        "hops": {str(k): v for k, v in sorted(Counter(r.get("hops") for r in rows).items())},
        "arms": {},
        "funnel_4hop_complete": {},
    }
    for arm in ("plain_small", "heading_fill"):
        out["arms"][arm] = {
            "best_evidence_recall": _avg(rows, arm, "best_evidence_recall"),
            "complete_evidence_set": _avg(rows, arm, "complete_evidence_set"),
            "evidence_precision": _avg(rows, arm, "evidence_precision"),
            "full_text_evidence_recall": _avg(rows, arm, "full_text_evidence_recall"),
            "selected_paragraphs": _avg(rows, arm, "selected_paragraphs"),
        }
    for hop in (2, 3, 4):
        sub = [r for r in rows if r.get("hops") == hop]
        out["funnel_4hop_complete"][str(hop)] = {
            "n": len(sub),
            "complete_evidence_set": round(
                mean(r["arms"]["heading_fill"]["complete_evidence_set"] for r in sub), 4
            ),
        }
    out["status"] = "retrieval-candidate-pool baseline only; R0-R4 generation not run"
    EVIDENCE.mkdir(parents=True, exist_ok=True)
    (EVIDENCE / "candidate_pool_baseline.json").write_text(
        json.dumps(out, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    return out


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--pool", type=Path, default=POOL)
    args = parser.parse_args()
    print(json.dumps(analyze(args.pool), ensure_ascii=False, indent=2, sort_keys=True))


if __name__ == "__main__":
    main()
