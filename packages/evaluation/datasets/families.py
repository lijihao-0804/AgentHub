"""Optional family isolation within a single evaluation dataset version."""

from collections.abc import Mapping, Sequence
from typing import Any
from unicodedata import normalize

from packages.core.errors.exceptions import AgentHubError


def normalized_identity(value: str) -> str:
    """Use the same comparison for dataset, calibration and confirmation identities."""
    return " ".join(normalize("NFKC", value).casefold().split())


def validate_family_splits(items: Sequence[Mapping[str, Any]]) -> None:
    """Compare family identities without rewriting the provenance used for hashing."""
    if not any("family_id" in item["source_provenance"] for item in items):
        return

    splits: dict[str, str] = {}
    for item in items:
        raw = item["source_provenance"].get("family_id")
        family = normalized_identity(raw) if isinstance(raw, str) else ""
        if not family:
            raise AgentHubError(
                "EVALUATION_DATASET_INVALID",
                "When used, source_provenance.family_id must be a non-empty string on every item.",
                422,
            )
        split = item["split"]
        if splits.setdefault(family, split) != split:
            raise AgentHubError(
                "EVALUATION_DATASET_INVALID",
                "A dataset family cannot span multiple splits.",
                422,
            )
