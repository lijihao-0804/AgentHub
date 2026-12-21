"""External benchmark adapters (V2-6d, D12). Pure mapping only; no bundled datasets.

Actual benchmark data/redistribution may be blocked by license/availability — adapters validate
schema and record source/version/license/transform metadata so a blocked import is visible.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from packages.evaluation.fact_verification import fact_inputs

SOURCE_META = {
    "bfcl": {"license": "Apache-2.0", "transform": "bfcl-to-agenthub-v1"},
    "scifact": {"license": "CC-BY-SA-4.0", "transform": "scifact-to-agenthub-v1"},
}


@dataclass(frozen=True)
class BenchmarkCase:
    case_key: str
    source: str
    source_version: str
    license: str
    transform: str
    payload: dict[str, Any]
    tags: tuple[str, ...] = field(default_factory=tuple)


def _require(record: dict[str, Any], *fields: str) -> None:
    missing = [name for name in fields if name not in record]
    if missing:
        raise ValueError(f"BENCHMARK_SCHEMA_UNSUPPORTED:{','.join(missing)}")


def adapt_bfcl(record: dict[str, Any], *, source_version: str = "v1") -> BenchmarkCase:
    _require(record, "id", "prompt", "expected_tool")
    meta = SOURCE_META["bfcl"]
    expected_arguments = record.get("expected_arguments")
    if expected_arguments is None:
        expected_arguments = record.get("arguments") or {}
    return BenchmarkCase(
        case_key=f"bfcl:{record['id']}",
        source="bfcl",
        source_version=source_version,
        license=meta["license"],
        transform=meta["transform"],
        payload={
            "input": record["prompt"],
            "expected_tool": record["expected_tool"],
            "expected_arguments": expected_arguments,
            "expected_tool_sequence": record.get("expected_tool_sequence"),
        },
        tags=("tool_call", "bfcl"),
    )


def adapt_scifact(record: dict[str, Any], *, source_version: str = "v1") -> BenchmarkCase:
    _require(record, "id", "claim", "label")
    fact_inputs(record)
    meta = SOURCE_META["scifact"]
    return BenchmarkCase(
        case_key=f"scifact:{record['id']}",
        source="scifact",
        source_version=source_version,
        license=meta["license"],
        transform=meta["transform"],
        payload={
            "claim": record["claim"],
            "evidence": record.get("evidence"),
            "label": record["label"],
        },
        tags=("fact_verification", "scifact"),
    )


def adapt_case(source: str, record: dict[str, Any], *, source_version: str = "v1") -> BenchmarkCase:
    if source == "bfcl":
        return adapt_bfcl(record, source_version=source_version)
    if source == "scifact":
        return adapt_scifact(record, source_version=source_version)
    raise ValueError(f"UNKNOWN_BENCHMARK_SOURCE:{source}")
