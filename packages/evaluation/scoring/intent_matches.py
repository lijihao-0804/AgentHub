"""Read-only discovery of published DEV material for a confirmed native recipe."""

from __future__ import annotations

from dataclasses import astuple
from typing import Any
from uuid import UUID

from sqlalchemy import case, func, select, tuple_
from sqlalchemy.ext.asyncio import AsyncSession

from packages.core.errors.exceptions import AgentHubError
from packages.evaluation.models import (
    EvaluationDataset,
    EvaluationDatasetItem,
    EvaluationDatasetSplit,
    EvaluationDatasetVersion,
    EvaluationDatasetVersionStatus,
)
from packages.evaluation.scoring.catalog import RECIPES, CaseShape, Recipe, conflicts
from packages.evaluation.scoring.models import EvaluationProfile, EvaluationProfileVersion
from packages.evaluation.scoring.preflight import case_shape_columns
from packages.evaluation.scoring.registry import profile_config_hash

_LIMIT = 6


def _accepted_shapes(recipe: Recipe, config: dict[str, Any]) -> list[CaseShape]:
    """Preflight the finite shapes of one category before applying them to every DEV row."""
    category = recipe.category
    if not category:
        return []
    candidates = [CaseShape(category)]
    # Discovery is narrower than admission. A generic scorer could otherwise
    # silently drop a citation requirement or a ticket postcondition.
    if category == "KNOWLEDGE_QA":
        candidates.append(CaseShape(category, closed=True))
        if recipe.key != "FACT_QA":
            candidates.append(CaseShape(category, cited=True))
    if category == "MULTI_STEP" and recipe.key != "MULTI_STEP":
        candidates.append(CaseShape(category, support=True))
    return [
        shape for shape in candidates if not conflicts({shape}, config, recipe.interactive or "v2")
    ]


def _datasets(workspace_id: UUID, recipe: Recipe, config: dict[str, Any]):
    dataset, version, item = EvaluationDataset, EvaluationDatasetVersion, EvaluationDatasetItem
    shapes = _accepted_shapes(recipe, config)
    category, *flags = case_shape_columns()
    eligible = tuple_(*flags).in_([astuple(shape)[1:] for shape in shapes])
    if recipe.key == "FACT_QA":
        # Malformed, nonempty references also fail the cited-answer preflight.
        # They must not become plain QA by falling through that check.
        eligible &= item.expected["citations"] == []
    return (
        select(version.dataset_id, version.id, dataset.name, version.version_number)
        .select_from(version)
        .join(
            dataset,
            (dataset.workspace_id == version.workspace_id) & (dataset.id == version.dataset_id),
        )
        .join(
            item,
            (item.workspace_id == version.workspace_id) & (item.dataset_version_id == version.id),
        )
        .where(
            version.workspace_id == workspace_id,
            version.status == EvaluationDatasetVersionStatus.PUBLISHED,
            item.split == EvaluationDatasetSplit.DEV,
        )
        .group_by(version.id, dataset.name)
        # Keep other categories in the group, but skip their JSON checks.
        .having(func.bool_and(case((category == recipe.category, eligible.is_(True)), else_=False)))
        .order_by(
            version.published_at.desc().nulls_last(), version.version_number.desc(), version.id
        )
        .limit(_LIMIT + 1)
    )


def _profiles(workspace_id: UUID, config: dict[str, Any]):
    profile, version = EvaluationProfile, EvaluationProfileVersion
    # Compare the stored fields too. Normalization can discard unknown scorer
    # fields and labels such as task_kind are not part of the frozen identity.
    return (
        select(version.id, profile.name, version.revision)
        .select_from(version)
        .join(
            profile,
            (profile.workspace_id == version.workspace_id) & (profile.id == version.profile_id),
        )
        .where(
            version.workspace_id == workspace_id,
            version.status == "PUBLISHED",
            version.profile_hash == profile_config_hash(config),
            version.scorers == config["scorers"],
            version.quality_weights == config["quality_weights"],
            version.quality_threshold == config.get("quality_threshold"),
            version.missing_policy == config["missing_policy"],
            version.aggregation == config["aggregation"],
            version.evidence_requirements == {},
            version.success_requirements == {},
            version.safety_requirements == {},
        )
        .order_by(version.published_at.desc().nulls_last(), version.revision.desc(), version.id)
        .limit(_LIMIT + 1)
    )


async def match_development(
    session: AsyncSession, workspace_id: UUID, recipe_key: str
) -> dict[str, Any]:
    recipe = next((r for r in RECIPES if r.key == recipe_key and r.category), None)
    if recipe is None:
        raise AgentHubError(
            "EVALUATION_RECIPE_UNAVAILABLE", "Choose a native profile template.", 422
        )
    config = recipe.config()
    with session.no_autoflush:
        datasets = (await session.execute(_datasets(workspace_id, recipe, config))).all()
        profiles = (await session.execute(_profiles(workspace_id, config))).all()
    return {
        "datasets": [
            {"dataset_id": str(parent), "id": str(key), "name": name, "version": number}
            for parent, key, name, number in datasets[:_LIMIT]
        ],
        "profiles": [
            {"id": str(key), "name": name, "version": number}
            for key, name, number in profiles[:_LIMIT]
        ],
        "datasets_more": len(datasets) > _LIMIT,
        "profiles_more": len(profiles) > _LIMIT,
    }
