"""E4 R4 adaptive-trigger feature audit on the frozen MuSiQue candidate pool (free)."""

from __future__ import annotations

import json
import math
import re
from pathlib import Path
from statistics import mean

ROOT = Path(__file__).resolve().parents[3]
CAND = (ROOT / "benchmarks" / "public_rag" / "results" / "consumer-rag-20261023"
        / "confirmation-candidates-1" / "run.jsonl")
PREP = (ROOT / "benchmarks" / "public_rag" / "results" / "consumer-rag-20261023"
        / "confirmation-prepared-1" / "prepared.jsonl")
OUT = ROOT / "docs" / "reviews" / "evidence" / "exp-e4" / "adaptive_feature_audit.json"
STOP = {"what", "when", "where", "which", "who", "whom", "whose", "why", "how",
        "the", "and", "for", "with", "that", "this", "from", "were", "was", "did"}


def _quantiles(xs: list[float]) -> dict:
    xs = sorted(xs)
    n = len(xs)
    return {str(p): round(xs[min(n - 1, max(0, int(p * n) - 1))], 4) for p in (0.5, 0.9, 0.99)}


def main() -> dict:
    rows = [json.loads(x) for x in CAND.read_text(encoding="utf-8").splitlines() if x]
    prep = {}
    for line in PREP.read_text(encoding="utf-8").splitlines():
        rec = json.loads(line)
        q = next(m["content"] for m in rec["arms"]["legacy5"]["messages"]
                 if m["role"] == "user")
        prep[rec["query_id"]] = q
    feats = []
    for r in rows:
        ranking = r["arms"]["heading_fill"]["rerank_ranking"]
        scores = [x["rerank_score"] for x in ranking[:5]]
        all_scores = [x["rerank_score"] for x in ranking]
        exp = [math.exp(s) for s in all_scores]
        z = sum(exp)
        ent = -sum((e / z) * math.log(e / z) for e in exp) / math.log(len(exp))
        top5 = ranking[:5]
        docs = {x["document_id"] for x in top5}
        q = prep.get(r["query_id"], "")
        terms = {w for w in re.findall(r"[a-z0-9]+", q.lower())
                 if len(w) > 3 and w not in STOP}
        text = " ".join(str(x.get("snippet", "")) for x in top5).lower()
        cov = (
            (sum(1 for w in terms if w in text) / len(terms)) if (terms and text.strip()) else None
        )
        feats.append({
            "query_id": r["query_id"],
            "topk_mean_similarity_proxy": round(mean(scores), 4),
            "rerank_score_entropy": round(ent, 4),
            "rerank_score_gap": round(scores[0] - scores[1], 4),
            "source_document_count": len(docs),
            "query_entity_coverage": None if cov is None else round(cov, 4),
        })
    fields = {k: _quantiles([f[k] for f in feats])
              for k in feats[0] if k not in {"query_id", "query_entity_coverage"}}
    out = {"n": len(feats), "fields": fields,
           "query_entity_coverage": "unavailable (candidate pool has no snippet text)",
           "note": "topk_mean_similarity_proxy uses mean rerank score (probe only)"}
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps(out, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return out


if __name__ == "__main__":
    print(json.dumps(main(), ensure_ascii=False, indent=2))
