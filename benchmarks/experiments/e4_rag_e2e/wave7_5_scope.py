"""Freeze the Wave 7.5 7C-bis scope with strict graph isolation."""

from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
from typing import Any

from benchmarks.public_rag import musique_train_scope_audit as audit

from . import wave7_scope as w7

ROOT = w7.ROOT
DEFAULT_EXCLUSIONS = (ROOT / "docs/reviews/evidence/exp-e48/musique-train-scope.json",)
OUTPUT = ROOT / ".scratch/wave7.5-20261220/7c-bis-scope.json"
TARGETS = {2: 60, 3: 60}


def _manifest_ids(path: Path, by_id: dict[str, dict[str, Any]]) -> set[str]:
    data = json.loads(path.read_text(encoding="utf-8"))
    ids: list[str] = []
    if isinstance(data.get("selected_cases"), list):
        ids = [x["id"] for x in data["selected_cases"] if isinstance(x, dict)]
    else:
        for cohort in data.get("cohorts", {}).values():
            ids.extend(cohort.get("query_ids", []))
    if not ids or len(ids) != len(set(ids)):
        raise ValueError(f"exclusion manifest has no unique selected IDs: {path}")
    unknown = set(ids) - set(by_id)
    if unknown:
        raise ValueError(f"exclusion IDs are absent from official train: {sorted(unknown)[:3]}")
    return set(ids)


def build_scope(
    train_path: Path = w7.TRAIN,
    dev_path: Path = w7.DEV,
    exclusion_paths: tuple[Path, ...] = DEFAULT_EXCLUSIONS,
) -> dict[str, Any]:
    train, dev = audit.records(train_path), audit.records(dev_path)
    by_id = {str(row["id"]): row for row in train}
    if len(by_id) != len(train):
        raise ValueError("duplicate official train IDs")
    excluded_ids = set().union(*(_manifest_ids(path, by_id) for path in exclusion_paths))
    uf, groups = w7._group_records(train, dev)
    dev_ids = {str(row["id"]) for row in dev}
    dev_text = {audit.norm(str(row.get("question", ""))) for row in dev}
    dev_decomp = set().union(*(w7._subquestion_ids(row) for row in dev))
    blocked_roots = {uf.find(f"dev:{qid}") for qid in dev_ids}
    excluded_roots = {uf.find(f"train:{qid}") for qid in excluded_ids}
    excluded_text = {audit.norm(str(by_id[q].get("question", ""))) for q in excluded_ids}
    excluded_decomp = set().union(*(w7._subquestion_ids(by_id[q]) for q in excluded_ids))
    candidates = {2: [], 3: []}
    reject = {"dev": 0, "history_or_7b_bis": 0, "support_component": 0, "decomposition": 0}
    for row in train:
        qid, text = str(row["id"]), audit.norm(str(row.get("question", "")))
        root, decomp = uf.find(f"train:{qid}"), w7._subquestion_ids(row)
        if qid in dev_ids or text in dev_text:
            reject["dev"] += 1
            continue
        if qid in excluded_ids or text in excluded_text:
            reject["history_or_7b_bis"] += 1
            continue
        if root in blocked_roots or root in excluded_roots:
            reject["support_component"] += 1
            continue
        if decomp & (dev_decomp | excluded_decomp):
            reject["decomposition"] += 1
            continue
        hop = audit.hops(row)
        if hop in candidates:
            candidates[hop].append(row)
    selected: dict[str, list[str]] = {}
    selected_ids: set[str] = set()
    selected_groups: set[str] = set()
    selected_decomp: set[str] = set()
    for hop, target in TARGETS.items():
        pool = [
            r
            for r in candidates[hop]
            if groups[f"train:{r['id']}"] not in selected_groups
            and not (w7._subquestion_ids(r) & selected_decomp)
        ]
        pool.sort(key=lambda r: hashlib.sha256(f"wave7.5-7c-bis:{r['id']}".encode()).hexdigest())
        chosen = pool[:target]
        if len(chosen) != target:
            raise ValueError(f"7C-bis {hop}-hop shortfall: {len(chosen)}/{target}")
        ids = [str(r["id"]) for r in chosen]
        selected[str(hop)] = ids
        selected_ids.update(ids)
        selected_groups.update(groups[f"train:{q}"] for q in ids)
        for r in chosen:
            selected_decomp.update(w7._subquestion_ids(r))
    if len(selected_ids) != 120:
        raise AssertionError("scope is not 120 unique cases")
    return {
        "protocol": "wave7.5-7c-bis-strict-official-graph-v1",
        "status": "FROZEN_OFFLINE_NO_PROVIDER_DISPATCH",
        "source": {
            "train_sha256": audit.sha256_file(train_path),
            "dev_sha256": audit.sha256_file(dev_path),
            "train_count": len(train),
            "dev_count": len(dev),
        },
        "exclusions": [
            {
                "path": str(p),
                "sha256": audit.sha256_file(p),
                "selected_count": len(_manifest_ids(p, by_id)),
            }
            for p in exclusion_paths
        ],
        "cohort": {
            "query_ids_by_hop": selected,
            "query_ids": [q for ids in selected.values() for q in ids],
        },
        "isolation_audit": {
            "reject_counts": reject,
            "selected_count": 120,
            "selected_hop_counts": {k: len(v) for k, v in selected.items()},
            "selected_group_count": len(selected_groups),
            "selected_decomposition_count": len(selected_decomp),
            "zero_overlap_claim": True,
        },
    }


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--train", type=Path, default=w7.TRAIN)
    p.add_argument("--dev", type=Path, default=w7.DEV)
    p.add_argument("--output", type=Path, default=OUTPUT)
    p.add_argument("--exclude", type=Path, action="append", default=list(DEFAULT_EXCLUSIONS))
    a = p.parse_args()
    result = build_scope(a.train, a.dev, tuple(a.exclude))
    a.output.parent.mkdir(parents=True, exist_ok=True)
    a.output.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(result["isolation_audit"], indent=2))


if __name__ == "__main__":
    main()
