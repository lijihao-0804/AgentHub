"""CLOSE-03: three-level golden compatibility suite.

Validates deterministic evaluator outputs (full MetricValue: status/value/sample_count/
numerator/denominator/reason/evaluator_version), the frozen evaluator manifest hash, and
experiment artifact integrity (release-gate 3 hash shapes, snapshot/comparison body hashes).
"""

from __future__ import annotations

import json
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import pytest

from packages.core.canonical.json_hash import canonical_json_hash
from packages.evaluation import metrics as m
from packages.evaluation import release_gate as rg
from packages.evaluation.reproducibility import default_evaluator_manifest

GOLD = Path(__file__).resolve().parents[1] / "evaluation" / "golden"
_SCORER_FILES = sorted((GOLD / "scorer").glob("*.json"))


def _norm(obj):
    if isinstance(obj, dict):
        return {str(k): _norm(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_norm(v) for v in obj]
    if isinstance(obj, Decimal):
        return float(obj)
    if isinstance(obj, float) and (obj != obj or obj in (float("inf"), float("-inf"))):
        return str(obj)
    if obj is None or isinstance(obj, (bool, int, float, str)):
        return obj
    return str(obj)


def _load(path: Path):
    return json.loads(path.read_text(encoding="utf-8"))


@pytest.mark.parametrize("path", _SCORER_FILES, ids=[p.stem for p in _SCORER_FILES])
def test_scorer_golden_full_metric_value(path: Path) -> None:
    data = _load(path)
    evaluator = getattr(m, data["evaluator"])
    for case in data["cases"]:
        result = evaluator(case["expected"], case["observation"])
        actual = _norm({name: value.to_dict() for name, value in result.items()})
        assert actual == _norm(case["metrics"]), f"{path.stem}:{case['id']} changed"


def test_evaluator_manifest_golden() -> None:
    data = _load(GOLD / "evaluator_manifest" / "current_manifest.json")
    manifest = default_evaluator_manifest()
    assert _norm(manifest) == _norm(data["manifest"])
    assert canonical_json_hash(manifest) == data["manifest_hash"]


def test_release_gate_three_hash_shapes() -> None:
    data = _load(GOLD / "experiment_artifacts" / "release_gate.json")
    base = data["base"]
    shapes = data["shapes"]
    legacy_hash = rg._decision_hash_payload(**base, method_version=None)
    current_hash = rg._decision_hash_payload(
        **base, method_version=rg.RELEASE_GATE_METHOD_VERSION
    )
    # legacy NULL and pre-FIX-20 transitional v2 both use the legacy formula; current v2
    # binds method_version into the hash.
    assert shapes["legacy_null"]["decision_hash"] == legacy_hash
    assert shapes["transitional_v2"]["decision_hash"] == legacy_hash
    assert shapes["current_v2"]["decision_hash"] == current_hash
    for shape in shapes.values():
        decision = SimpleNamespace(
            comparison_hash=base["comparison_hash"],
            policy_hash=base["policy_hash"],
            status=base["status"],
            rule_results=base["rule_results"],
            reasons=base["reasons"],
            method_version=shape["method_version"],
            decision_hash=shape["decision_hash"],
        )
        rg._verify_decision_hash(decision)  # all three shapes verify


@pytest.mark.parametrize("name", ["metric_snapshot", "comparison"])
def test_artifact_body_hash_golden(name: str) -> None:
    data = _load(GOLD / "experiment_artifacts" / f"{name}.json")
    assert canonical_json_hash(data["body"]) == data["body_hash"]
