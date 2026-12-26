"""Closed projection of built-in coordinator results for per-run diagnostics."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from packages.agent_runtime.evidence_registry import RESEARCH_TOOL
from packages.core.research_batch import KEY, safe_batch


def coordinator_receipt(data: object, success: bool) -> dict:
    """Called only after the runtime verifies the built-in definition, never from MCP."""
    if not isinstance(data, Mapping):
        return {}
    children = data.get("subagent_results")
    stats = data.get("orchestration_metrics")
    if not isinstance(children, list) or not isinstance(stats, Mapping):
        return {}
    if any(
        not isinstance(row, Mapping)
        or type(row.get("context_isolated")) is not bool
        or type(row.get("status")) is not str
        for row in children
    ):
        return {}
    depth = stats.get("max_depth")
    isolated = stats.get("context_isolated")
    if type(depth) is not int or type(isolated) is not bool:
        return {}
    batch = safe_batch(
        {
            "workers": stats.get("worker_count"),
            "completed": stats.get("succeeded_count"),
            "isolated": isolated and all(c["context_isolated"] for c in children),
            "writes_blocked": stats.get("write_tools_blocked"),
            "coordinator_ok": success,
            "depth_bounded": depth == 1,
        }
    )
    if (
        batch is None
        or batch["workers"] != len(children)
        or batch["completed"] != sum(row["status"] == "SUCCEEDED" for row in children)
    ):
        return {}
    return {KEY: batch}


def observed_batches(steps: Sequence[Any]) -> list[dict] | None:
    """All delegations must carry one matching trusted receipt, including earlier attempts."""
    batches = []
    for row in steps:
        if row.kind != "TOOL_EXECUTE":
            continue
        meta = row.safe_metadata or {}
        names = meta.get("tool_identities")
        if not isinstance(names, list):
            if KEY in meta:
                return None
            continue
        if RESEARCH_TOOL not in names and KEY not in meta:
            continue
        receipt = safe_batch(meta.get(KEY))
        if receipt is None or names.count(RESEARCH_TOOL) != 1 or row.status != "SUCCEEDED":
            return None
        results = meta.get("tool_results")
        if not isinstance(results, list):
            return None
        found = [
            r for r in results if isinstance(r, Mapping) and r.get("tool_identity") == RESEARCH_TOOL
        ]
        expected = "SUCCESS" if receipt["coordinator_ok"] else "ERROR"
        if len(found) != 1 or found[0].get("status") != expected:
            return None
        batches.append(receipt)
    # Absence of a recorded dispatch cannot establish that none took place.
    return batches or None
