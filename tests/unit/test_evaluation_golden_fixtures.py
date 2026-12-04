"""V2-0 compatibility golden: deterministic evaluator outputs must not change.

If a value differs, a metric version bump is required instead of editing history.
"""

from __future__ import annotations

import json
from decimal import Decimal
from pathlib import Path

import pytest

from packages.evaluation import metrics as m

_FIXTURE = Path(__file__).resolve().parents[1] / "evaluation" / "golden" / "legacy_metrics_v1.json"
_PAYLOAD = json.loads(_FIXTURE.read_text(encoding="utf-8"))


def _num(value: object) -> object:
    if isinstance(value, Decimal):
        return float(value)
    return value


def test_golden_fixture_schema_and_baseline() -> None:
    assert _PAYLOAD["schema"] == "evaluation-golden-fixtures/v1"
    assert len(_PAYLOAD["baseline_sha"]) == 40
    assert _PAYLOAD["cases"]


@pytest.mark.parametrize("case", _PAYLOAD["cases"], ids=[c["id"] for c in _PAYLOAD["cases"]])
def test_legacy_metric_golden_is_unchanged(case: dict) -> None:
    evaluator = getattr(m, case["evaluator"])
    result = evaluator(case["expected"], case["observation"])
    actual = {
        name: {"status": str(value.status), "value": _num(value.value)}
        for name, value in result.items()
    }
    assert actual == case["metrics"]
