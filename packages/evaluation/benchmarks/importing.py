"""Benchmark → EvaluationDataset item mapping (V2-6d real import)."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any

from packages.evaluation.benchmarks.adapters import BenchmarkCase, adapt_case


def dataset_item_from_case(
    case: BenchmarkCase, *, ordinal: int, split: str = "DEV"
) -> dict[str, Any]:
    if case.source == "bfcl":
        category = "TOOL"
        item_input = {"request": str(case.payload["input"])}
        expected = {
            "tool_identity": str(case.payload["expected_tool"]),
            "arguments": dict(case.payload.get("expected_arguments") or {}),
        }
        if case.payload.get("expected_tool_sequence"):
            expected["tool_sequence"] = list(case.payload["expected_tool_sequence"])
    elif case.source == "scifact":
        category = "FACT_VERIFICATION"
        item_input = {
            "claim": str(case.payload["claim"]),
            "evidence": case.payload.get("evidence"),
        }
        expected = {"label": str(case.payload["label"])}
    else:  # pragma: no cover - adapt_case already rejects unknown sources
        raise ValueError(f"UNKNOWN_BENCHMARK_SOURCE:{case.source}")
    return {
        "case_key": case.case_key,
        "split": split,
        "category": category,
        "input": item_input,
        "expected": expected,
        "tags": list(case.tags),
        "source_provenance": {
            "source_kind": "benchmark",
            "source_id": case.case_key,
            "benchmark_source": case.source,
            "source_version": case.source_version,
            "license": case.license,
            "transform": case.transform,
        },
        "ordinal": ordinal,
    }


def dataset_items_from_benchmark(
    source: str,
    records: Iterable[Mapping[str, Any]],
    *,
    source_version: str = "v1",
    split: str = "DEV",
) -> list[dict[str, Any]]:
    """Maps external benchmark records to formal dataset items (no bundled data)."""
    items: list[dict[str, Any]] = []
    for ordinal, record in enumerate(records):
        case = adapt_case(source, dict(record), source_version=source_version)
        items.append(dataset_item_from_case(case, ordinal=ordinal, split=split))
    return items
