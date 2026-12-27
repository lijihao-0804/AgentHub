"""Read only structural flags. No prompts, answers, case IDs, exposure or model access."""

from __future__ import annotations

from typing import Any
from uuid import UUID

from sqlalchemy import String, case, column, func, literal_column, select
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncSession

from packages.core.errors.exceptions import AgentHubError
from packages.evaluation.closed_tasks import CLOSED_EVIDENCE_V1
from packages.evaluation.models import (
    EvaluationDatasetItem,
    EvaluationDatasetVersion,
    EvaluationDatasetVersionStatus,
)
from packages.evaluation.scoring.catalog import CaseShape, conflicts, preview
from packages.evaluation.scoring.identity import verify_profile_identity
from packages.evaluation.scoring.models import EvaluationProfileVersion


def _scripted_contract():
    item = EvaluationDatasetItem
    return (
        (item.category == "MULTI_STEP")
        & item.input["scenario"].astext.is_not(None)
        & item.expected["execution_contract"].astext.is_not(None)
    )


# Python str.strip() and PostgreSQL btrim() have different defaults.
_STRIP_CHARS = "".join(
    chr(n)
    for n in (*range(33), 133, 160, 5760, *range(8192, 8203), 8232, 8233, 8239, 8287, 12288)
    if chr(n).isspace()
)


def _usable_cited_answer():
    """Match the cited-answer contract inside PostgreSQL and return one flag only."""
    item = EvaluationDatasetItem
    ids = item.expected["citations"]
    raw = item.expected["answer"]
    members = func.jsonb_array_elements(ids).table_valued(column("value", JSONB))
    value = members.c.value
    handle = value.op("#>>", return_type=String)(literal_column("'{}'"))
    valid = (
        (func.jsonb_typeof(value) == "string")
        & func.length(handle).between(1, 256)
        & (func.btrim(handle, _STRIP_CHARS) == handle)
    )
    all_unique = (
        select(func.count(func.distinct(handle)).filter(valid) == func.count())
        .select_from(members)
        .correlate(item)
        .scalar_subquery()
    )
    return case(
        (
            (item.category == "KNOWLEDGE_QA")
            & (func.jsonb_typeof(raw) == "string")
            & (func.btrim(item.expected["answer"].astext, _STRIP_CHARS) != "")
            & (func.jsonb_typeof(ids) == "array"),
            case((func.jsonb_array_length(ids).between(1, 256), all_unique), else_=False),
        ),
        else_=False,
    )


def case_shape_columns():
    """SQL expressions in CaseShape field order, shared by preview and discovery."""
    item = EvaluationDatasetItem
    return (
        item.category,
        func.coalesce(item.expected["scoring_strategy"].astext == CLOSED_EVIDENCE_V1, False),
        _usable_cited_answer(),
        _scripted_contract(),
        func.coalesce(item.input["scenario"]["fixture_kind"].astext == "support_customer", False),
    )


async def _shapes(
    session: AsyncSession, workspace: UUID, dataset: UUID, split: str
) -> set[CaseShape]:
    item = EvaluationDatasetItem
    rows = await session.execute(
        select(*case_shape_columns())
        .where(
            item.workspace_id == workspace,
            item.dataset_version_id == dataset,
            item.split == split,
        )
        .distinct()
    )
    shapes = {CaseShape(*row) for row in rows}
    if not shapes:
        raise AgentHubError(
            "EVALUATION_DATASET_SPLIT_EMPTY", "The selected dataset split has no cases.", 422
        )
    return shapes


async def preview_profile(
    session: AsyncSession,
    workspace_id: UUID,
    dataset_version_id: UUID,
    split: str,
    profile_version_id: UUID | None,
    interactive_version: str | None = None,
) -> dict[str, Any]:
    version = await session.scalar(
        select(EvaluationDatasetVersion.status).where(
            EvaluationDatasetVersion.workspace_id == workspace_id,
            EvaluationDatasetVersion.id == dataset_version_id,
        )
    )
    if version is None:
        raise AgentHubError(
            "EVALUATION_DATASET_VERSION_NOT_FOUND", "The dataset version was not found.", 404
        )
    if version != EvaluationDatasetVersionStatus.PUBLISHED:
        raise AgentHubError(
            "EVALUATION_DATASET_NOT_PUBLISHED", "Use a published dataset version.", 422
        )
    config = None
    if profile_version_id is not None:
        profile = await session.scalar(
            select(EvaluationProfileVersion).where(
                EvaluationProfileVersion.workspace_id == workspace_id,
                EvaluationProfileVersion.id == profile_version_id,
            )
        )
        if profile is None:
            raise AgentHubError(
                "EVALUATION_PROFILE_VERSION_NOT_FOUND", "The profile was not found.", 404
            )
        config = verify_profile_identity(profile).config
    shapes = await _shapes(session, workspace_id, dataset_version_id, split)
    return preview(shapes, config, split, interactive_version or "v2")


def require_agent_capabilities(config: dict, runtime: dict) -> None:
    from packages.core.research_batch import delegation_configured

    if any(
        s["type"] == "MULTI_AGENT_ORCHESTRATION"
        and s["version"] == "v2"
        and s["role"] in {"REQUIRED", "SAFETY"}
        for s in config["scorers"]
    ) and not delegation_configured(runtime):
        raise AgentHubError(
            "EVALUATION_AGENT_CAPABILITY_REQUIRED",
            "This profile requires an agent with research delegation enabled.",
            422,
        )


async def require_compatible(session, experiment, config: dict | None) -> None:
    if config is None:
        # Check existence only, also for older published data predating the
        # scripted-scenario contract restriction.
        item = EvaluationDatasetItem
        unsupported = select(item.id).where(
            item.workspace_id == experiment.workspace_id,
            item.dataset_version_id == experiment.dataset_version_id,
            item.split == experiment.split,
            (item.category == "FACT_VERIFICATION") | _scripted_contract(),
        )
        if not await session.scalar(select(unsupported.exists())):
            return
        raise AgentHubError(
            "EVALUATION_PROFILE_INCOMPATIBLE",
            "The selected split cannot be scored by this driver without a compatible profile.",
            422,
        )
    else:
        shapes = await _shapes(
            session, experiment.workspace_id, experiment.dataset_version_id, experiment.split
        )
    manifest = experiment.evaluator_manifest or {}
    interactive = manifest.get("evaluator_versions", {}).get("interactive-evaluator", "v2")
    reasons = conflicts(shapes, config, interactive)
    if reasons:
        raise AgentHubError(
            "EVALUATION_PROFILE_INCOMPATIBLE",
            "The scoring profile cannot evaluate the selected split.",
            422,
        )
