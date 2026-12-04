"""V2-6d unit: benchmark adapters map schema + record license/version."""

from __future__ import annotations

import pytest

from packages.evaluation.benchmarks import adapt_bfcl, adapt_case, adapt_scifact


def test_bfcl_adapter() -> None:
    case = adapt_bfcl({"id": "1", "prompt": "weather?", "expected_tool": "get_weather"})
    assert case.case_key == "bfcl:1"
    assert case.license == "Apache-2.0"
    assert case.payload["expected_tool"] == "get_weather"


def test_scifact_adapter() -> None:
    case = adapt_scifact({"id": "2", "claim": "x causes y", "label": "SUPPORT"})
    assert case.case_key == "scifact:2"
    assert case.payload["label"] == "SUPPORT"


def test_unsupported_schema_and_source() -> None:
    with pytest.raises(ValueError):
        adapt_bfcl({"id": "1"})
    with pytest.raises(ValueError):
        adapt_case("nope", {})


def test_adapt_case_dispatch() -> None:
    case = adapt_case("bfcl", {"id": "9", "prompt": "p", "expected_tool": "t"})
    assert case.source == "bfcl"
