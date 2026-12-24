"""One optional evaluator for explicit per-execution obligations on frozen trajectories."""

from collections.abc import Mapping
from typing import Any

from packages.evaluation.interactive_semantics import NATIVE_INTERACTIVE_EVALUATOR_VERSIONS

MANIFEST_KEY = "execution-outcome-evaluator"
VERSION = "execution-outcome-v1"
METRIC_NAMES = (
    "verified_execution_recall",
    "execution_contract_met",
    "matched_subsequent_success_rate",
)


def frozen_execution_outcome_version(manifest: Mapping[str, Any] | None) -> str | None:
    """Legacy experiments must never acquire new denominators on replay."""
    versions = manifest.get("evaluator_versions") if isinstance(manifest, Mapping) else None
    if not isinstance(versions, Mapping) or MANIFEST_KEY not in versions:
        return None
    if (
        versions[MANIFEST_KEY] != VERSION
        or versions.get("trajectory-evaluator") != "trajectory-v1"
        or versions.get("tool-evaluator") != "v2"
        or versions.get("interactive-evaluator")
        not in ("v2", *NATIVE_INTERACTIVE_EVALUATOR_VERSIONS)
        or type(manifest.get("observation_schema_version")) is not int
        or manifest["observation_schema_version"] != 3
    ):
        raise ValueError("EXPERIMENT_EVALUATOR_VERSION_MISMATCH")
    return VERSION
