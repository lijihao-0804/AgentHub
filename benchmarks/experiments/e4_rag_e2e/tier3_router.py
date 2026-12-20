"""Offline retrieval-visible Tier3 route fitting; hop labels never enter features."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from .p1_05_router import FEATURE_NAMES, compute_router_features, fit_rule_router

FORBIDDEN_KEYS = {"hop", "hops", "hop_count", "supporting", "answer", "gold", "label"}


def _assert_visible(row: Mapping[str, Any]) -> None:
    bad = FORBIDDEN_KEYS & {str(k).casefold() for k in row}
    if bad:
        raise ValueError(f"non retrieval-visible fields supplied: {sorted(bad)}")


def fit_tier3_route(rows: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    features, deltas, groups, costs = [], [], [], []
    for row in rows:
        _assert_visible(row)
        ranked = row.get("ranked_passages")
        question = row.get("question")
        if not isinstance(question, str) or not isinstance(ranked, list):
            raise ValueError("route row needs question/ranked_passages")
        features.append(compute_router_features(question, ranked))
        deltas.append(float(row.get("route_delta", 0.0)))
        groups.append(str(row.get("group", "all")))
        costs.append(float(row.get("route_cost", 1.0)))
    router = fit_rule_router(features, deltas, costs=costs, min_branch_size=1)
    return {
        "schema": "wave7.5-tier3-route-policy-v1",
        "feature_names": list(FEATURE_NAMES),
        "fit_rows": len(rows),
        "policy": router.to_dict(),
        "paid_runs_performed": 0,
        "training_fields": ["question", "ranked_passages", "route_delta", "route_cost", "group"],
    }


def write_policy(rows_path: Path, output: Path) -> None:
    rows = [json.loads(x) for x in rows_path.read_text(encoding="utf-8").splitlines() if x.strip()]
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(fit_tier3_route(rows), indent=2) + "\n", encoding="utf-8")
