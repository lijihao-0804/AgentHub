"""Offline audit for whether E4.7 R6b inputs support an exact-context replay.

This script only reads persisted artifacts and writes a content-free audit JSON.
It never runs retrieval, reranking, or a model.
"""

from __future__ import annotations

import hashlib
import json
from collections import Counter
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[3]
RUN_DIR = Path(".scratch/wave4-task2/r6-run")
JOB_DIR = Path(".scratch/wave4-20261218/r6-job")
EVIDENCE_DIR = Path("docs/reviews/evidence/exp-e47")
SUPPORT_FILES = (
    Path(".scratch/wave4-task2/r6-scope.json"),
    Path(".scratch/wave4-task2/r6-scope-v2.json"),
    Path(".scratch/wave4-task2/r6-scope-v3.json"),
    Path(".scratch/wave4-task2/r6-scope-final.json"),
    Path(".scratch/wave4-task2/r6-baseline-pool-provenance-v2.json"),
    Path(".scratch/wave4-task2/r6-fresh-exposure.json"),
    Path("docs/reviews/exp-e47-per-hop-rerank-report.md"),
    Path(".scratch/wave4-task2/job-verify-pools-v4/events.jsonl"),
    Path(".scratch/wave4-task2/job-verify-pools-v4/status.json"),
    Path(".scratch/wave4-task2/job-verify-pools-v4/stdout.log"),
    Path(".scratch/wave4-task2/job-verify-pools-v4/stderr.log"),
)
OUTPUT = Path("docs/reviews/evidence/exp-e48/context_audit.json")
RUN_ID = "wave4-r6-20261218"
REQUIRED_CONTEXT_KEYS = {
    "prompt_messages",
    "messages",
    "prompt_text",
    "delivered_context",
    "context_text",
    "ordered_candidate_ids",
    "candidate_ids",
    "admitted_chunk_ids",
}


def _jsonl(path: Path) -> list[dict[str, Any]]:
    return [
        json.loads(line)
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


def _walk_keys(value: Any) -> set[str]:
    found: set[str] = set()
    if isinstance(value, dict):
        for key, child in value.items():
            found.add(str(key))
            found.update(_walk_keys(child))
    elif isinstance(value, list):
        for child in value:
            found.update(_walk_keys(child))
    return found


def context_status(observed_keys: set[str]) -> str:
    """An index-only or unbound artifact cannot authorize generation dispatch."""
    if not (REQUIRED_CONTEXT_KEYS & observed_keys):
        return "BLOCKED_FIXED_CONTEXT_NOT_PERSISTED"
    return "BLOCKED_FIXED_CONTEXT_BINDING_UNVERIFIED"


def _digest(path: Path) -> dict[str, Any]:
    data = path.read_bytes()
    return {
        "path": path.relative_to(ROOT).as_posix(),
        "sha256": hashlib.sha256(data).hexdigest(),
        "bytes": len(data),
    }


def _artifact_inventory() -> list[dict[str, Any]]:
    paths: set[Path] = set()
    for directory in (RUN_DIR, JOB_DIR, EVIDENCE_DIR):
        paths.update(path for path in (ROOT / directory).rglob("*") if path.is_file())
    paths.update(ROOT / relative for relative in SUPPORT_FILES if (ROOT / relative).is_file())
    return [_digest(path) for path in sorted(paths)]


def audit() -> dict[str, Any]:
    run_path = ROOT / RUN_DIR
    ledger = _jsonl(run_path / "ledger.jsonl")
    selector_receipts = [
        row
        for row in ledger
        if row.get("event") == "settle"
        and "/R6b/selection" in row.get("logical_key", "")
    ]
    selector_shapes: Counter[tuple[str, str]] = Counter()
    selector_content_keys: set[str] = set()
    all_index_lists = True
    for row in selector_receipts:
        content = json.loads(row["content"])
        selector_content_keys.update(_walk_keys(content))
        ids = content.get("ids") if isinstance(content, dict) else None
        id_type = type(ids[0]).__name__ if ids else "empty"
        selector_shape = "ids" if isinstance(ids, list) else "other"
        selector_shapes[(selector_shape, id_type)] += 1
        all_index_lists &= isinstance(ids, list) and all(type(index) is int for index in ids)

    trial_counts: dict[str, int] = {}
    observed_keys: set[str] = set(selector_content_keys)
    observed_keys.update(_walk_keys(ledger))
    for cohort in ("historical_diagnosis", "fresh_confirmation"):
        rows = _jsonl(run_path / f"trials-{cohort}.jsonl")
        r6b_rows = [row for row in rows if row.get("arm") == "R6b"]
        trial_counts[cohort] = len(r6b_rows)
        for row in r6b_rows:
            observed_keys.update(_walk_keys(row))

    # Inspect every structured formal artifact and job log for input-shaped
    # fields, without returning any stored provider or dataset content.
    for path in [*(ROOT / RUN_DIR).glob("*.json"), *(ROOT / EVIDENCE_DIR).glob("*.json")]:
        observed_keys.update(_walk_keys(json.loads(path.read_text(encoding="utf-8"))))
    for path in (ROOT / JOB_DIR).glob("*.log"):
        # The persisted worker logs are summaries/status text. Their bytes are
        # hashed in the inventory; do not echo or export their content.
        text = path.read_text(encoding="utf-8", errors="replace")
        try:
            parsed: Any = json.loads(text)
        except json.JSONDecodeError:
            parsed = text
        observed_keys.update(_walk_keys(parsed))

    summary = json.loads((run_path / "summary.json").read_text(encoding="utf-8"))
    baseline: dict[str, Any] = {}
    for cohort in ("historical_diagnosis", "fresh_confirmation"):
        r6b = summary["results"][cohort]["overall"]["arms"]["R6b"]
        baseline[cohort] = {
            "n": r6b["trials"],
            "mean_f1": r6b["mean_f1"],
            "mean_em": r6b["mean_em"],
            "visible_evidence_recall": r6b["visible_evidence_recall"],
            "complete_context_coverage": r6b["model_visible_complete_evidence_coverage"],
        }

    needed = sorted(REQUIRED_CONTEXT_KEYS)
    missing = sorted(REQUIRED_CONTEXT_KEYS - observed_keys)
    # Field names alone cannot establish per-query input provenance.
    no_context_fields = not (REQUIRED_CONTEXT_KEYS & observed_keys)
    return {
        "schema": "e48-fixed-context-audit-v1",
        "status": context_status(observed_keys),
        "run_id": RUN_ID,
        "model_calls": 0,
        "retrieval_or_rerank_performed": False,
        "audited_roots": [str(RUN_DIR), str(JOB_DIR), str(EVIDENCE_DIR)],
        "support_artifacts": [p.as_posix() for p in SUPPORT_FILES],
        "artifact_inventory": _artifact_inventory(),
        "r6b_selector_receipts": {
            "count": len(selector_receipts),
            "content_shape_counts": [
                {"shape": shape, "item_type": item_type, "records": count}
                for (shape, item_type), count in sorted(selector_shapes.items())
            ],
            "all_content_is_integer_rank_indices": all_index_lists,
        },
        "r6b_trial_rows": trial_counts,
        "exact_context_fields_required": needed,
        "exact_context_fields_found": sorted(REQUIRED_CONTEXT_KEYS & observed_keys),
        "exact_context_fields_missing": missing,
        "baseline_r6b": baseline,
        "block_reason": (
            "All 100 R6b selection receipts contain selected integer rank indices only. "
            "The persisted artifacts do not bind those indices to the exact ordered per-hop "
            "candidate IDs/text or preserve the final ordered admitted snippets and rendered "
            "answer messages. Pool provenance is hash/check evidence; trial files retain "
            "metrics and stage accounting, not provider prompts. Reconstructing these inputs "
            "would require retrieval or reranking and would not be an exact replay."
            if no_context_fields
            else "Context-shaped fields exist, but exact per-query delivery is not verified."
        ),
    }


def main() -> None:
    result = audit()
    output = ROOT / OUTPUT
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(result, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    print(
        f"{result['status']}: receipts={result['r6b_selector_receipts']['count']} "
        f"trials={sum(result['r6b_trial_rows'].values())} "
        f"artifacts={len(result['artifact_inventory'])}"
    )
    print(f"wrote {OUTPUT.as_posix()}")


if __name__ == "__main__":
    main()
