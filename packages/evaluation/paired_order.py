"""Frozen case order for two-arm, three-wave experiments."""

from collections.abc import Sequence
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from packages.core.errors.exceptions import AgentHubError
from packages.evaluation.models import (
    EvaluationDatasetItem,
    EvaluationExperiment,
    EvaluationExperimentVariant,
)

PAIRED_WAVES_V1 = "paired-waves-v1"
BLOCK_SIZE = 8
REPETITIONS = 3


def order_slots(size: int) -> list[tuple[int, int, int]]:
    """Return planned (item, variant, repetition) ordinals, independent of worker timing."""
    if type(size) is not int or size <= 0:
        raise ValueError("paired-waves-v1 requires a positive integer item count")
    return [
        (item, (item + wave + visit) % 2, wave)
        for wave in range(REPETITIONS)
        for start in range(0, size, BLOCK_SIZE)
        for visit in range(2)
        for item in range(start, min(start + BLOCK_SIZE, size))
    ]


def frozen_case_order(policy: dict[str, Any] | None) -> str | None:
    """Only absence selects the original item / variant / repetition ordering."""
    if policy is None:
        return None
    if not isinstance(policy, dict):
        raise ValueError("Invalid evaluation budget policy")
    if "case_order" not in policy:
        return None
    order = policy["case_order"]
    if type(order) is not str or order != PAIRED_WAVES_V1:
        raise ValueError("Unsupported evaluation case_order")
    return order


async def verify_case_order(
    session: AsyncSession,
    experiment: EvaluationExperiment,
    variants: Sequence[EvaluationExperimentVariant] | None = None,
) -> None:
    """Check only ordinal metadata for the selected split, before exposure and dispatch."""
    try:
        if frozen_case_order(experiment.budget_policy) is None:
            return
    except ValueError as exc:
        raise AgentHubError("EVALUATION_BUDGET_POLICY_INVALID", str(exc), 422) from exc

    arm = EvaluationExperimentVariant
    if variants is None:
        arms = await session.scalars(
            select(arm.ordinal).where(
                arm.workspace_id == experiment.workspace_id,
                arm.experiment_id == experiment.id,
            )
        )
    else:
        arms = (variant.ordinal for variant in variants)
    if experiment.repetitions != REPETITIONS or sorted(arms) != [0, 1]:
        raise AgentHubError(
            "EVALUATION_BUDGET_POLICY_INVALID",
            "paired-waves-v1 requires variants 0 and 1 and three repetitions.",
            422,
        )
    item = EvaluationDatasetItem
    ordinals = await session.scalars(
        select(item.ordinal)
        .where(
            item.workspace_id == experiment.workspace_id,
            item.dataset_version_id == experiment.dataset_version_id,
            item.split == experiment.split,
        )
        .order_by(item.ordinal)
    )
    positions = list(ordinals)
    if not positions or any(i != ordinal for i, ordinal in enumerate(positions)):
        raise AgentHubError(
            "EVALUATION_BUDGET_POLICY_INVALID",
            "paired-waves-v1 requires a nonempty split with contiguous item ordinals from zero.",
            422,
        )
