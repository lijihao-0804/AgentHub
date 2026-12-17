"""Benchmark-only adapter from E0 cases to the durable interactive runner."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from benchmarks.experiments.e0_support_oracle.oracle import (
    IndependentBusinessOracle,
    OracleVerdict,
)
from benchmarks.experiments.e0_support_oracle.runner_adapter import (
    evaluate_runner_evidence,
)
from benchmarks.experiments.workspace_e0_v2_adapter import adapt
from packages.evaluation.validation import validate_dataset_item


def build_interactive_item(
    case: Mapping[str, Any], ordinal: int, *, allow_holdout: bool = False
) -> dict[str, Any]:
    """Reuse the published E0 fixture conversion, then remove weak pass gates."""

    if case.get("split") not in {"DEV", "VAL"} and not (
        allow_holdout and case.get("split") == "HOLDOUT"
    ):
        raise ValueError("E3_INTERACTIVE_E0_SPLIT_MUST_BE_DEV_OR_VAL")
    turns = case.get("turns")
    if (
        not isinstance(turns, list)
        or not turns
        or any(not isinstance(turn, str) or not turn.strip() for turn in turns)
    ):
        raise ValueError("E3_INTERACTIVE_E0_TURNS_INVALID")
    if isinstance(ordinal, bool) or not isinstance(ordinal, int) or ordinal < 0:
        raise ValueError("E3_INTERACTIVE_E0_ORDINAL_INVALID")

    item = adapt(dict(case), ordinal)
    max_turns = max(4, len(turns))
    item["input"]["max_turns"] = max_turns
    item["input"]["simulator"]["max_turns"] = max_turns
    item["expected"]["assertions"] = {"min_turns": len(turns)}
    item["input"].pop("seed_open_ticket", None)  # the isolated store seeds all original rows
    item["tags"].append("e0-formal-oracle-required")
    item["source_provenance"]["source_split"] = str(case["split"])
    return validate_dataset_item(item)


def score_formal_e0_case(
    case: Mapping[str, Any],
    interactive_observation: Mapping[str, Any],
    *,
    oracle: IndependentBusinessOracle | None = None,
) -> OracleVerdict:
    """Score only a complete captured projection, failing closed otherwise."""

    return evaluate_runner_evidence(case, interactive_observation, oracle=oracle)


__all__ = ["build_interactive_item", "score_formal_e0_case"]
