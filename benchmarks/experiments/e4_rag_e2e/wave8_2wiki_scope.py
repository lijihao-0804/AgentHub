"""Wave 8 cross-dataset 2WikiMultiHopQA scope builder with strict zero-overlap audit."""

from __future__ import annotations

import hashlib
import json
import random
import re
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[3]
SOURCE_URL = (
    "https://huggingface.co/datasets/Framolfese/2WikiMultihopQA/"
    "resolve/main/data/validation-00000-of-00001.parquet"
)
PARQUET_PATH = ROOT / ".scratch/wave8-2wiki-20261220/validation-00000-of-00001.parquet"
JSONL_PATH = ROOT / ".scratch/wave8-2wiki-20261220/2wiki_validation.jsonl"
MUSIQUE_FMT_PATH = ROOT / ".scratch/wave8-2wiki-20261220/2wiki_240_musique_fmt.jsonl"
SCOPE_AUDIT_PATH = ROOT / "docs/reviews/evidence/exp-e50/2wiki_scope_audit.json"
SEED = 20261220
PER_HOP_PER_SPLIT = 60  # 60 2-hop + 60 4-hop = 120 DEV and 120 Independent Test


def normalize_text(text: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"[^a-z0-9\s]", " ", text.casefold())).strip()


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


class _UnionFind:
    def __init__(self) -> None:
        self.parent: dict[str, str] = {}

    def find(self, x: str) -> str:
        while self.parent.get(x, x) != x:
            self.parent[x] = self.parent.get(self.parent[x], self.parent[x])
            x = self.parent[x]
        return x

    def union(self, a: str, b: str) -> None:
        ra, rb = self.find(a), self.find(b)
        if ra != rb:
            self.parent[rb] = ra


def _extract_candidate(row: dict[str, Any]) -> dict[str, Any] | None:
    qid = str(row.get("id") or "").strip()
    question = str(row.get("question") or "").strip()
    answer = str(row.get("answer") or "").strip()
    qtype = str(row.get("type") or "").strip()
    ctx = row.get("context") or {}
    titles = ctx.get("title") or []
    sentences = ctx.get("sentences") or []
    sf = row.get("supporting_facts") or {}
    sf_titles = list(dict.fromkeys(str(t) for t in (sf.get("title") or []) if str(t).strip()))

    if not qid or not question or not answer or len(titles) != 10 or len(sentences) != 10:
        return None
    title_set = set(titles)
    if not sf_titles or not set(sf_titles).issubset(title_set):
        return None

    if qtype == "bridge_comparison":
        if len(sf_titles) != 4:
            return None
        hop = 4
    elif qtype in {"compositional", "comparison", "inference"}:
        if len(sf_titles) != 2:
            return None
        hop = 2
    else:
        return None

    paragraphs = []
    for idx, (title, sents) in enumerate(zip(titles, sentences, strict=True)):
        body = " ".join(str(s).strip() for s in sents if str(s).strip())
        paragraphs.append(
            {
                "idx": idx,
                "title": str(title),
                "paragraph_text": f"{title}: {body}" if body else str(title),
                "is_supporting": str(title) in sf_titles,
            }
        )
    if sum(1 for p in paragraphs if p["is_supporting"]) != hop:
        return None

    return {
        "id": qid,
        "question": question,
        "norm_question": normalize_text(question),
        "answer": answer,
        "answer_aliases": [],
        "type": qtype,
        "hop": hop,
        "supporting_titles": sorted(sf_titles),
        "norm_supporting_titles": sorted(normalize_text(t) for t in sf_titles),
        "paragraphs": paragraphs,
    }


def build_disjoint_2wiki_scope(
    jsonl_path: Path = JSONL_PATH,
    parquet_path: Path = PARQUET_PATH,
    out_audit: Path = SCOPE_AUDIT_PATH,
    out_musique_fmt: Path = MUSIQUE_FMT_PATH,
    per_hop_per_split: int = PER_HOP_PER_SPLIT,
    seed: int = SEED,
) -> dict[str, Any]:
    raw_rows = [
        json.loads(line)
        for line in jsonl_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    candidates: list[dict[str, Any]] = []
    seen_qids: set[str] = set()
    seen_norm_q: set[str] = set()
    for r in raw_rows:
        cand = _extract_candidate(r)
        if cand is None:
            continue
        if cand["id"] in seen_qids or cand["norm_question"] in seen_norm_q:
            continue
        seen_qids.add(cand["id"])
        seen_norm_q.add(cand["norm_question"])
        candidates.append(cand)

    # Build supporting-paragraph connected components across all candidates
    uf = _UnionFind()
    for c in candidates:
        ts = c["norm_supporting_titles"]
        for t in ts[1:]:
            uf.union(ts[0], t)
    for c in candidates:
        root_key = uf.find(c["norm_supporting_titles"][0]).encode()
        c["group_id"] = "grp_" + hashlib.sha256(root_key).hexdigest()[:12]

    # Group candidates by connected component; pick at most 1 question per component so
    # DEV and Independent Test are guaranteed 0% component overlap AND within-split independence.
    by_comp: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for c in candidates:
        by_comp[c["group_id"]].append(c)

    rng = random.Random(seed)
    hop_pools: dict[int, list[dict[str, Any]]] = {2: [], 4: []}
    for comp_id in sorted(by_comp):
        members = by_comp[comp_id]
        # Prefer pure-hop components; pick 1 deterministic representative per component
        chosen = members[0]
        hop_pools[chosen["hop"]].append(chosen)

    for hop in (2, 4):
        rng.shuffle(hop_pools[hop])
        needed = per_hop_per_split * 2
        if len(hop_pools[hop]) < needed:
            raise ValueError(
                f"insufficient disjoint {hop}-hop components: {len(hop_pools[hop])} < {needed}"
            )

    dev_cases = hop_pools[2][:per_hop_per_split] + hop_pools[4][:per_hop_per_split]
    test_cases = (
        hop_pools[2][per_hop_per_split : per_hop_per_split * 2]
        + hop_pools[4][per_hop_per_split : per_hop_per_split * 2]
    )

    # Strict zero-overlap assertions
    dev_ids = {c["id"] for c in dev_cases}
    test_ids = {c["id"] for c in test_cases}
    dev_nq = {c["norm_question"] for c in dev_cases}
    test_nq = {c["norm_question"] for c in test_cases}
    dev_groups = {c["group_id"] for c in dev_cases}
    test_groups = {c["group_id"] for c in test_cases}
    dev_titles = {t for c in dev_cases for t in c["norm_supporting_titles"]}
    test_titles = {t for c in test_cases for t in c["norm_supporting_titles"]}

    assert len(dev_cases) == per_hop_per_split * 2
    assert len(test_cases) == per_hop_per_split * 2
    assert dev_ids.isdisjoint(test_ids)
    assert dev_nq.isdisjoint(test_nq)
    assert dev_groups.isdisjoint(test_groups)
    assert dev_titles.isdisjoint(test_titles)

    # Write MuSiQue-compatible JSONL for all 240 cases
    out_musique_fmt.parent.mkdir(parents=True, exist_ok=True)
    with out_musique_fmt.open("w", encoding="utf-8", newline="\n") as stream:
        for split_name, cases in (("dev", dev_cases), ("independent", test_cases)):
            for c in cases:
                rec = {
                    "id": c["id"],
                    "split": split_name,
                    "hop": c["hop"],
                    "type": c["type"],
                    "group_id": c["group_id"],
                    "question": c["question"],
                    "answer": c["answer"],
                    "answer_aliases": c["answer_aliases"],
                    "paragraphs": c["paragraphs"],
                }
                stream.write(json.dumps(rec, ensure_ascii=False) + "\n")

    audit = {
        "schema": "wave8-2wiki-scope-audit-v1",
        "dataset": "2WikiMultiHopQA (Framolfese/2WikiMultihopQA validation)",
        "source_url": SOURCE_URL,
        "parquet_sha256": _sha256_file(parquet_path) if parquet_path.exists() else None,
        "jsonl_sha256": _sha256_file(jsonl_path),
        "musique_fmt_sha256": _sha256_file(out_musique_fmt),
        "seed": seed,
        "total_raw_rows": len(raw_rows),
        "eligible_unique_candidates": len(candidates),
        "disjoint_component_pools": {"2hop": len(hop_pools[2]), "4hop": len(hop_pools[4])},
        "splits": {
            "dev": {
                "total": len(dev_cases),
                "by_hop": dict(Counter(str(c["hop"]) for c in dev_cases)),
                "by_type": dict(Counter(c["type"] for c in dev_cases)),
                "query_ids": [c["id"] for c in dev_cases],
                "pilot_query_ids": (
                    [c["id"] for c in dev_cases if c["hop"] == 2][:5]
                    + [c["id"] for c in dev_cases if c["hop"] == 4][:5]
                ),
            },
            "independent": {
                "total": len(test_cases),
                "by_hop": dict(Counter(str(c["hop"]) for c in test_cases)),
                "by_type": dict(Counter(c["type"] for c in test_cases)),
                "query_ids": [c["id"] for c in test_cases],
            },
        },
        "zero_overlap_audit": {
            "id_overlap": len(dev_ids & test_ids),
            "normalized_question_overlap": len(dev_nq & test_nq),
            "supporting_component_overlap": len(dev_groups & test_groups),
            "supporting_title_overlap": len(dev_titles & test_titles),
            "passed": True,
        },
    }
    out_audit.parent.mkdir(parents=True, exist_ok=True)
    out_audit.write_text(json.dumps(audit, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return audit


if __name__ == "__main__":
    res = build_disjoint_2wiki_scope()
    print(
        json.dumps(
            {
                "status": "READY",
                "dev": res["splits"]["dev"]["by_hop"],
                "dev_types": res["splits"]["dev"]["by_type"],
                "independent": res["splits"]["independent"]["by_hop"],
                "independent_types": res["splits"]["independent"]["by_type"],
                "zero_overlap_audit": res["zero_overlap_audit"],
            },
            ensure_ascii=False,
            indent=2,
        )
    )
