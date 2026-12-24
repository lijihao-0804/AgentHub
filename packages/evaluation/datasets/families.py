"""Optional family isolation within a single evaluation dataset version."""

from collections.abc import Mapping, Sequence
from typing import Any
from unicodedata import normalize

from packages.core.canonical.json_hash import canonical_json_hash
from packages.core.errors.exceptions import AgentHubError


def normalized_identity(value: str) -> str:
    """Use the same comparison for dataset, calibration and confirmation identities."""
    return " ".join(normalize("NFKC", value).casefold().split())


def _prompt_identity(item: Mapping[str, Any]) -> tuple[str, ...] | None:
    """Compare complete prompts across categories, independent of labels and provenance."""
    data = item["input"]
    category = item["category"]
    if category == "MULTI_STEP" and "scenario" in data:
        # Task is only the opening turn. Preserve turn boundaries.
        return ("text", *(normalized_identity(turn) for turn in data["scenario"]["user_turns"]))
    if category == "PREFIX_REGRESSION":
        messages = [
            (msg["role"], normalized_identity(msg["content"])) for msg in data["prefix_messages"]
        ]
        context = {k: v for k, v in data.items() if k not in {"prefix_messages", "source_run_id"}}
        return ("prefix", canonical_json_hash([messages, context]))
    if category == "INTERACTIVE":
        # The same opening task may exercise different simulated customers.
        scenario = [data["environment_ref"], data["simulator"], data.get("seed_open_ticket")]
        return ("interactive", canonical_json_hash(scenario), normalized_identity(data["task"]))
    for key in ("question", "query", "claim", "request", "action", "task", "scenario"):
        value = data.get(key)
        if isinstance(value, str):
            return ("text", normalized_identity(value))
    return None


def _annotation(source: Mapping[str, Any], key: str) -> str:
    raw = source.get(key)
    identity = normalized_identity(raw) if isinstance(raw, str) else ""
    if not identity:
        raise AgentHubError(
            "EVALUATION_DATASET_INVALID",
            f"When used, source_provenance.{key} must be a non-empty string on every item.",
            422,
        )
    return identity


def validate_observed_copies(
    items: Sequence[Mapping[str, Any]], observed: Sequence[Mapping[str, Any]]
) -> None:
    """Catch relabelled copies in mixed batches without requiring legacy family metadata."""
    holdout = [item for item in items if item["split"] == "HOLDOUT"]
    if not holdout:
        return
    prompts = {_prompt_identity(item) for item in observed}
    prompts.discard(None)
    sources = [item["source_provenance"] for item in observed]
    source_ids = {_annotation(source, "source_id") for source in sources}
    groups = {
        _annotation(source, "source_group_id") for source in sources if "source_group_id" in source
    }
    for item in holdout:
        source = item["source_provenance"]
        if (
            _prompt_identity(item) in prompts
            or _annotation(source, "source_id") in source_ids
            or (
                groups
                and "source_group_id" in source
                and _annotation(source, "source_group_id") in groups
            )
        ):
            raise AgentHubError(
                "EVALUATION_DATASET_INVALID", "An observed case cannot enter HOLDOUT.", 422
            )


def validate_family_splits(items: Sequence[Mapping[str, Any]], *, strict: bool = False) -> None:
    """Strict publication requires both annotations, even for untagged versions."""
    if not strict and not any("family_id" in item["source_provenance"] for item in items):
        return

    grouped = strict or any("source_group_id" in item["source_provenance"] for item in items)
    families: dict[str, str] = {}
    groups: dict[str, str] = {}
    prompts: dict[tuple[str, ...], str] = {}
    for item in items:
        source = item["source_provenance"]
        family = _annotation(source, "family_id")
        split = item["split"]
        if families.setdefault(family, split) != split:
            raise AgentHubError(
                "EVALUATION_DATASET_INVALID",
                "A dataset family cannot span multiple splits.",
                422,
            )
        if grouped:
            group = _annotation(source, "source_group_id")
            if groups.setdefault(group, split) != split:
                raise AgentHubError(
                    "EVALUATION_DATASET_INVALID",
                    "A dataset source group cannot span multiple splits.",
                    422,
                )
        prompt = _prompt_identity(item)
        if prompt is not None and prompts.setdefault(prompt, split) != split:
            raise AgentHubError(
                "EVALUATION_DATASET_INVALID",
                "A normalized prompt cannot span multiple splits.",
                422,
            )
