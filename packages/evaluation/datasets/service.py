"""Application services for workspace-scoped M7-A evaluation data."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from typing import Any, NoReturn
from uuid import UUID

from sqlalchemy import delete, func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from packages.agent_runtime.models import AgentRun, RunStep
from packages.control_plane.audit import append_audit
from packages.control_plane.enums import OrganizationRole
from packages.control_plane.models import (
    OrganizationMembership,
    User,
    Workspace,
    WorkspaceMembership,
)
from packages.control_plane.rbac import WORKSPACE_ADMIN
from packages.core.errors.exceptions import AgentHubError
from packages.core.execution_context.models import WorkspaceExecutionContext
from packages.evaluation.datasets.families import validate_family_splits
from packages.evaluation.datasets.validation import (
    dataset_content_hash,
    require_dev_split,
    validate_dataset_items,
    validate_observed_sources,
)
from packages.evaluation.models import (
    EvaluationDataset,
    EvaluationDatasetItem,
    EvaluationDatasetVersion,
    EvaluationDatasetVersionStatus,
    EvaluationHoldoutAnswerGrant,
    PricingSnapshot,
)
from packages.evaluation.reproducibility import pricing_snapshot_content_hash

_RUN_INPUT_FIELDS = {
    "RETRIEVAL": "query",
    "KNOWLEDGE_QA": "question",
    "TOOL": "request",
    "NO_ANSWER": "question",
    "APPROVAL": "action",
    "MULTI_STEP": "task",
    "FAILURE": "scenario",
    "INTERACTIVE": "task",
}


class EvaluationDatasetService:
    async def create_dataset(
        self,
        session: AsyncSession,
        *,
        context: WorkspaceExecutionContext,
        name: str,
        description: str | None = None,
    ) -> EvaluationDataset:
        self._require_permission(context, "evaluation_manage")
        workspace_id = self._workspace_id(context)
        normalized_name = name.strip()
        if not normalized_name:
            raise AgentHubError("EVALUATION_DATASET_INVALID", "Dataset name is required.", 422)
        dataset = EvaluationDataset(
            workspace_id=workspace_id,
            name=normalized_name,
            description=description.strip() if description else None,
            created_by=self._user_id(context),
        )
        session.add(dataset)
        await session.commit()
        return dataset

    async def list_datasets(
        self,
        session: AsyncSession,
        *,
        context: WorkspaceExecutionContext,
        limit: int | None = None,
        offset: int = 0,
    ) -> tuple[list[EvaluationDataset], int]:
        self._require_permission(context, "workspace_read")
        workspace_id = self._workspace_id(context)
        total = await session.scalar(
            select(func.count())
            .select_from(EvaluationDataset)
            .where(EvaluationDataset.workspace_id == workspace_id)
        )
        statement = (
            select(EvaluationDataset)
            .where(EvaluationDataset.workspace_id == workspace_id)
            .order_by(EvaluationDataset.created_at, EvaluationDataset.id)
            .offset(offset)
        )
        if limit is not None:
            statement = statement.limit(limit)
        result = await session.scalars(statement)
        return list(result), int(total or 0)

    async def get_dataset(
        self,
        session: AsyncSession,
        *,
        context: WorkspaceExecutionContext,
        dataset_id: UUID,
    ) -> EvaluationDataset:
        self._require_permission(context, "workspace_read")
        dataset = await session.scalar(
            select(EvaluationDataset).where(
                EvaluationDataset.workspace_id == self._workspace_id(context),
                EvaluationDataset.id == dataset_id,
            )
        )
        if dataset is None:
            self._not_found()
        return dataset

    async def create_version(
        self,
        session: AsyncSession,
        *,
        context: WorkspaceExecutionContext,
        dataset_id: UUID,
        items: Sequence[Mapping[str, Any]],
        schema_version: int = 1,
        commit: bool = True,
    ) -> EvaluationDatasetVersion:
        self._require_permission(context, "evaluation_manage")
        if schema_version < 1:
            raise AgentHubError("EVALUATION_DATASET_INVALID", "schema_version is invalid.", 422)
        normalized_items = validate_dataset_items(items)
        if schema_version < 2 and any(
            item["category"] == "MULTI_STEP" and "scenario" in item["input"]
            for item in normalized_items
        ):
            raise AgentHubError(
                "EVALUATION_DATASET_INVALID", "Scenario datasets require schema_version 2.", 422
            )
        content_hash = dataset_content_hash(normalized_items, schema_version=schema_version)
        workspace_id = self._workspace_id(context)
        dataset = await session.scalar(
            select(EvaluationDataset)
            .where(
                EvaluationDataset.workspace_id == workspace_id,
                EvaluationDataset.id == dataset_id,
            )
            .with_for_update()
        )
        if dataset is None:
            self._not_found()
        version_number = (
            await session.scalar(
                select(func.coalesce(func.max(EvaluationDatasetVersion.version_number), 0)).where(
                    EvaluationDatasetVersion.workspace_id == workspace_id,
                    EvaluationDatasetVersion.dataset_id == dataset_id,
                )
            )
        ) + 1
        version = EvaluationDatasetVersion(
            workspace_id=workspace_id,
            dataset_id=dataset_id,
            version_number=version_number,
            schema_version=schema_version,
            content_hash=content_hash,
            status=EvaluationDatasetVersionStatus.DRAFT,
            created_by=self._user_id(context),
        )
        session.add(version)
        await session.flush()
        session.add_all(
            [
                EvaluationDatasetItem(
                    workspace_id=workspace_id,
                    dataset_version_id=version.id,
                    case_key=item["case_key"],
                    split=item["split"],
                    category=item["category"],
                    input=item["input"],
                    expected=item["expected"],
                    tags=item["tags"],
                    source_provenance=item["source_provenance"],
                    ordinal=item["ordinal"],
                )
                for item in normalized_items
            ]
        )
        try:
            if commit:
                await session.commit()
            else:
                await session.flush()
        except IntegrityError as exc:
            await session.rollback()
            raise AgentHubError(
                "EVALUATION_DATASET_VERSION_CREATE_FAILED",
                "The dataset version could not be recorded.",
                409,
            ) from exc
        return version

    async def create_version_from_run(
        self,
        session: AsyncSession,
        *,
        context: WorkspaceExecutionContext,
        dataset_id: UUID,
        base_version_id: UUID,
        run_id: UUID,
        case_key: str,
        split: str = "DEV",
        category: str,
        expected: Mapping[str, Any],
        tags: Sequence[str],
        cutoff_step_index: int | None = None,
        available_actions: Sequence[str] | None = None,
        provenance_extra: Mapping[str, Any] | None = None,
        commit: bool = True,
    ) -> EvaluationDatasetVersion:
        """Create a draft version by importing one observed AgentRun safely.

        The run is evidence only.  The caller owns ``expected`` and the
        server derives the input and provenance from the persisted run.
        """

        self._require_permission(context, "evaluation_manage")
        require_dev_split(split)
        workspace_id = self._workspace_id(context)
        dataset = await session.scalar(
            select(EvaluationDataset)
            .where(
                EvaluationDataset.workspace_id == workspace_id,
                EvaluationDataset.id == dataset_id,
            )
            .with_for_update()
        )
        if dataset is None:
            self._not_found()

        from packages.evaluation.online.reuse import importable_run

        run = await session.scalar(
            select(AgentRun)
            .where(*importable_run(workspace_id, self._user_id(context)), AgentRun.id == run_id)
            .with_for_update(read=True)
            .execution_options(populate_existing=True)
        )
        if run is None:
            raise AgentHubError("AGENT_RUN_NOT_FOUND", "The agent run was not found.", 404)

        base_version = await session.scalar(
            select(EvaluationDatasetVersion).where(
                EvaluationDatasetVersion.workspace_id == workspace_id,
                EvaluationDatasetVersion.dataset_id == dataset_id,
                EvaluationDatasetVersion.id == base_version_id,
            )
        )
        if base_version is None:
            self._not_found()

        item_rows = await session.scalars(
            select(EvaluationDatasetItem)
            .where(
                EvaluationDatasetItem.workspace_id == workspace_id,
                EvaluationDatasetItem.dataset_version_id == base_version_id,
            )
            .order_by(EvaluationDatasetItem.ordinal, EvaluationDatasetItem.id)
        )
        base_items = [
            {
                "case_key": item.case_key,
                "split": item.split,
                "category": item.category,
                "input": item.input,
                "expected": item.expected,
                "tags": item.tags,
                "source_provenance": item.source_provenance,
                "ordinal": item.ordinal,
            }
            for item in item_rows
        ]
        if cutoff_step_index is not None and (
            isinstance(cutoff_step_index, bool) or cutoff_step_index < 0
        ):
            raise AgentHubError(
                "EVALUATION_DATASET_INVALID",
                "cutoff_step_index must be a non-negative integer.",
                422,
            )

        derived_input: dict[str, Any]
        effective_cutoff: int | None = cutoff_step_index
        if category == "PREFIX_REGRESSION":
            steps = list(
                await session.scalars(
                    select(RunStep)
                    .where(
                        RunStep.workspace_id == workspace_id,
                        RunStep.agent_run_id == run.id,
                    )
                    .order_by(RunStep.sequence_number, RunStep.id)
                )
            )
            derived_input, effective_cutoff = derive_prefix_regression_input(
                run=run,
                steps=steps,
                cutoff_step_index=cutoff_step_index,
                available_actions=available_actions,
            )
        else:
            derived_input = derive_run_input(category, run.input_text)

        if any(
            item["source_provenance"].get("source_kind") == "agent_run"
            and item["source_provenance"].get("source_id") == str(run.id)
            and (
                category != "PREFIX_REGRESSION"
                or item["source_provenance"].get("cutoff_step_index") == effective_cutoff
            )
            for item in base_items
        ):
            raise AgentHubError(
                "EVALUATION_DATASET_SOURCE_DUPLICATE",
                "This agent run is already imported into the base dataset version.",
                409,
            )

        source_provenance: dict[str, Any] = {
            "source_kind": "agent_run",
            "source_id": str(run.id),
            "agent_version_id": str(run.agent_version_id),
            "resolved_spec_hash": run.resolved_spec_hash,
            "observed_status": run.status,
            "observed_failure_code": run.failure_code,
        }
        if category == "PREFIX_REGRESSION" and effective_cutoff is not None:
            source_provenance["cutoff_step_index"] = effective_cutoff
        if provenance_extra:
            if set(provenance_extra) & set(source_provenance):
                raise AgentHubError(
                    "EVALUATION_DATASET_INVALID", "Provenance cannot replace run identity.", 422
                )
            source_provenance.update(provenance_extra)
        imported_item = {
            "case_key": case_key,
            "split": split,
            "category": category,
            "input": derived_input,
            "expected": dict(expected),
            "tags": list(tags),
            "source_provenance": source_provenance,
            "ordinal": max((item["ordinal"] for item in base_items), default=-1) + 1,
        }
        return await self.create_version(
            session,
            context=context,
            dataset_id=dataset_id,
            items=[*base_items, imported_item],
            schema_version=base_version.schema_version,
            commit=commit,
        )

    async def list_versions(
        self,
        session: AsyncSession,
        *,
        context: WorkspaceExecutionContext,
        dataset_id: UUID,
    ) -> list[EvaluationDatasetVersion]:
        self._require_permission(context, "workspace_read")
        workspace_id = self._workspace_id(context)
        await self._require_dataset(session, workspace_id, dataset_id)
        result = await session.scalars(
            select(EvaluationDatasetVersion)
            .where(
                EvaluationDatasetVersion.workspace_id == workspace_id,
                EvaluationDatasetVersion.dataset_id == dataset_id,
            )
            .order_by(EvaluationDatasetVersion.version_number.desc())
        )
        return list(result)

    async def get_version(
        self,
        session: AsyncSession,
        *,
        context: WorkspaceExecutionContext,
        dataset_id: UUID,
        version_id: UUID,
    ) -> EvaluationDatasetVersion:
        self._require_permission(context, "workspace_read")
        version = await session.scalar(
            select(EvaluationDatasetVersion).where(
                EvaluationDatasetVersion.workspace_id == self._workspace_id(context),
                EvaluationDatasetVersion.dataset_id == dataset_id,
                EvaluationDatasetVersion.id == version_id,
            )
        )
        if version is None:
            self._not_found()
        return version

    async def list_version_items(
        self,
        session: AsyncSession,
        *,
        context: WorkspaceExecutionContext,
        dataset_id: UUID,
        version_id: UUID,
    ) -> list[EvaluationDatasetItem]:
        await self.get_version(
            session, context=context, dataset_id=dataset_id, version_id=version_id
        )
        result = await session.scalars(
            select(EvaluationDatasetItem)
            .where(
                EvaluationDatasetItem.workspace_id == self._workspace_id(context),
                EvaluationDatasetItem.dataset_version_id == version_id,
            )
            .order_by(EvaluationDatasetItem.ordinal, EvaluationDatasetItem.id)
        )
        return list(result)

    async def set_holdout_answer_access(
        self,
        session: AsyncSession,
        *,
        context: WorkspaceExecutionContext,
        dataset_id: UUID,
        user_id: UUID,
        granted: bool,
    ) -> None:
        self._require_permission(context, WORKSPACE_ADMIN)
        dataset = await self.get_dataset(session, context=context, dataset_id=dataset_id)
        workspace_id = dataset.workspace_id
        actor_id = self._user_id(context)
        organization_id = UUID(context.organization.organization_id)
        role = await session.scalar(
            select(OrganizationMembership.role)
            .join(Workspace, Workspace.organization_id == OrganizationMembership.organization_id)
            .join(User, User.id == OrganizationMembership.user_id)
            .where(
                Workspace.id == workspace_id,
                OrganizationMembership.organization_id == organization_id,
                OrganizationMembership.user_id == actor_id,
                User.is_active.is_(True),
            )
            .with_for_update(read=True, of=(OrganizationMembership, User))
        )
        if role not in {OrganizationRole.OWNER, OrganizationRole.ADMIN}:
            raise AgentHubError("FORBIDDEN", "You do not have permission.", 403)
        if granted:
            member = await session.scalar(
                select(WorkspaceMembership.user_id)
                .where(
                    WorkspaceMembership.workspace_id == workspace_id,
                    WorkspaceMembership.user_id == user_id,
                )
                .with_for_update(read=True, key_share=True)
            )
            if member is None:
                raise AgentHubError("RESOURCE_NOT_FOUND", "Resource was not found.", 404)
            statement = (
                insert(EvaluationHoldoutAnswerGrant)
                .values(workspace_id=workspace_id, dataset_id=dataset_id, user_id=user_id)
                .on_conflict_do_nothing()
            )
        else:
            statement = delete(EvaluationHoldoutAnswerGrant).where(
                EvaluationHoldoutAnswerGrant.workspace_id == workspace_id,
                EvaluationHoldoutAnswerGrant.dataset_id == dataset_id,
                EvaluationHoldoutAnswerGrant.user_id == user_id,
            )
        changed = await session.scalar(statement.returning(EvaluationHoldoutAnswerGrant.user_id))
        if changed is not None:
            append_audit(
                session,
                action=(
                    "evaluation.holdout_answer_grant"
                    if granted
                    else "evaluation.holdout_answer_revoke"
                ),
                resource_type="evaluation_dataset",
                resource_id=str(dataset_id),
                request_id=context.request_id,
                actor_user_id=actor_id,
                organization_id=organization_id,
                workspace_id=workspace_id,
                safe_metadata={"user_id": str(user_id)},
            )
        await session.commit()

    async def record_holdout_answer_read(
        self,
        session: AsyncSession,
        *,
        context: WorkspaceExecutionContext,
        version: EvaluationDatasetVersion,
        answer_count: int,
    ) -> bool:
        if answer_count == 0:
            return False
        workspace_id = self._workspace_id(context)
        actor_id = self._user_id(context)
        grant = await session.scalar(
            select(EvaluationHoldoutAnswerGrant.user_id)
            .where(
                EvaluationHoldoutAnswerGrant.workspace_id == workspace_id,
                EvaluationHoldoutAnswerGrant.dataset_id == version.dataset_id,
                EvaluationHoldoutAnswerGrant.user_id == actor_id,
            )
            .with_for_update(read=True)
        )
        if grant is None:
            return False
        append_audit(
            session,
            action="evaluation.holdout_answer_read",
            resource_type="evaluation_dataset_version",
            resource_id=str(version.id),
            request_id=context.request_id,
            actor_user_id=actor_id,
            organization_id=UUID(context.organization.organization_id),
            workspace_id=workspace_id,
            safe_metadata={"dataset_id": str(version.dataset_id), "answer_count": answer_count},
        )
        # The API commits this audit before making the answer response visible.
        return True

    async def publish_version(
        self,
        session: AsyncSession,
        *,
        context: WorkspaceExecutionContext,
        dataset_id: UUID,
        version_id: UUID,
        strict: bool = False,
    ) -> EvaluationDatasetVersion:
        self._require_permission(context, "evaluation_manage")
        workspace_id = self._workspace_id(context)
        version = await session.scalar(
            select(EvaluationDatasetVersion)
            .where(
                EvaluationDatasetVersion.workspace_id == workspace_id,
                EvaluationDatasetVersion.dataset_id == dataset_id,
                EvaluationDatasetVersion.id == version_id,
            )
            .with_for_update()
        )
        if version is None:
            self._not_found()
        if version.status == EvaluationDatasetVersionStatus.PUBLISHED:
            raise AgentHubError(
                "EVALUATION_DATASET_IMMUTABLE",
                "Published dataset versions are immutable.",
                409,
            )
        item_rows = await session.scalars(
            select(EvaluationDatasetItem)
            .where(
                EvaluationDatasetItem.workspace_id == workspace_id,
                EvaluationDatasetItem.dataset_version_id == version_id,
            )
            .order_by(EvaluationDatasetItem.ordinal, EvaluationDatasetItem.id)
        )
        items = [
            {
                "case_key": item.case_key,
                "split": item.split,
                "category": item.category,
                "input": item.input,
                "expected": item.expected,
                "tags": item.tags,
                "source_provenance": item.source_provenance,
                "ordinal": item.ordinal,
            }
            for item in item_rows
        ]
        if (
            dataset_content_hash(items, schema_version=version.schema_version)
            != version.content_hash
        ):
            raise AgentHubError(
                "EVALUATION_DATASET_INTEGRITY_ERROR",
                "The dataset version content hash does not match its items.",
                409,
            )
        # Recheck drafts created before the import policy was introduced.
        validate_observed_sources(items)
        if strict:
            validate_family_splits(items, strict=True)
        version.status = EvaluationDatasetVersionStatus.PUBLISHED
        version.published_at = datetime.now(UTC)
        await session.commit()
        return version

    async def create_pricing_snapshot(
        self,
        session: AsyncSession,
        *,
        context: WorkspaceExecutionContext,
        name: str,
        provider: str,
        model: str,
        currency: str,
        input_price_per_1m: Decimal | str | int,
        output_price_per_1m: Decimal | str | int,
        cached_input_price_per_1m: Decimal | str | int | None,
        effective_at: datetime,
        source_note: str,
    ) -> PricingSnapshot:
        self._require_permission(context, "evaluation_manage")
        workspace_id = self._workspace_id(context)
        normalized_name = self._required_text(name, "name")
        normalized_provider = self._required_text(provider, "provider")
        normalized_model = self._required_text(model, "model")
        normalized_note = self._required_text(source_note, "source_note")
        normalized_currency = currency.strip().upper()
        if len(normalized_currency) != 3 or not normalized_currency.isalpha():
            raise AgentHubError(
                "EVALUATION_PRICING_INVALID", "currency must be a 3-letter code.", 422
            )
        if effective_at.tzinfo is None or effective_at.utcoffset() is None:
            raise AgentHubError(
                "EVALUATION_PRICING_INVALID",
                "effective_at must include a timezone.",
                422,
            )
        input_price = self._money(input_price_per_1m, "input_price_per_1m")
        output_price = self._money(output_price_per_1m, "output_price_per_1m")
        cached_price = (
            self._money(cached_input_price_per_1m, "cached_input_price_per_1m")
            if cached_input_price_per_1m is not None
            else None
        )
        snapshot = PricingSnapshot(
            workspace_id=workspace_id,
            name=normalized_name,
            provider=normalized_provider,
            model=normalized_model,
            currency=normalized_currency,
            input_price_per_1m=input_price,
            output_price_per_1m=output_price,
            cached_input_price_per_1m=cached_price,
            effective_at=effective_at,
            source_note=normalized_note,
            created_by=self._user_id(context),
        )
        snapshot.content_hash = pricing_snapshot_content_hash(snapshot)
        session.add(snapshot)
        try:
            await session.commit()
        except IntegrityError as exc:
            await session.rollback()
            raise AgentHubError(
                "EVALUATION_PRICING_CREATE_FAILED",
                "The pricing snapshot could not be recorded.",
                409,
            ) from exc
        return snapshot

    async def list_pricing_snapshots(
        self,
        session: AsyncSession,
        *,
        context: WorkspaceExecutionContext,
    ) -> list[PricingSnapshot]:
        self._require_permission(context, "workspace_read")
        result = await session.scalars(
            select(PricingSnapshot)
            .where(PricingSnapshot.workspace_id == self._workspace_id(context))
            .order_by(PricingSnapshot.effective_at.desc(), PricingSnapshot.id)
        )
        return list(result)

    @staticmethod
    async def _require_dataset(
        session: AsyncSession, workspace_id: UUID, dataset_id: UUID
    ) -> EvaluationDataset:
        dataset = await session.scalar(
            select(EvaluationDataset).where(
                EvaluationDataset.workspace_id == workspace_id,
                EvaluationDataset.id == dataset_id,
            )
        )
        if dataset is None:
            EvaluationDatasetService._not_found()
        return dataset

    @staticmethod
    def _money(value: Decimal | str | int, field: str) -> Decimal:
        if isinstance(value, float):
            raise AgentHubError("EVALUATION_PRICING_INVALID", f"{field} must not be a float.", 422)
        try:
            decimal_value = Decimal(str(value))
        except (InvalidOperation, ValueError):
            raise AgentHubError("EVALUATION_PRICING_INVALID", f"{field} is invalid.", 422) from None
        if decimal_value.is_nan() or decimal_value.is_infinite() or decimal_value < 0:
            raise AgentHubError("EVALUATION_PRICING_INVALID", f"{field} is invalid.", 422)
        try:
            quantized = decimal_value.quantize(Decimal("0.00000001"))
        except InvalidOperation:
            raise AgentHubError("EVALUATION_PRICING_INVALID", f"{field} is invalid.", 422) from None
        if decimal_value != quantized:
            raise AgentHubError(
                "EVALUATION_PRICING_INVALID", f"{field} supports at most 8 decimals.", 422
            )
        return quantized

    @staticmethod
    def _required_text(value: str, field: str) -> str:
        normalized = value.strip()
        if not normalized:
            raise AgentHubError("EVALUATION_PRICING_INVALID", f"{field} is required.", 422)
        return normalized

    @staticmethod
    def _require_permission(context: WorkspaceExecutionContext, permission: str) -> None:
        if permission not in context.permissions:
            raise AgentHubError("FORBIDDEN", "You do not have permission.", 403)

    @staticmethod
    def _workspace_id(context: WorkspaceExecutionContext) -> UUID:
        try:
            return UUID(context.workspace_id)
        except ValueError:
            raise AgentHubError("INVALID_WORKSPACE", "Workspace context is invalid.", 500) from None

    @staticmethod
    def _user_id(context: WorkspaceExecutionContext) -> UUID:
        if context.user_id is None:
            raise AgentHubError("AUTHENTICATION_REQUIRED", "Authentication is required.", 401)
        try:
            return UUID(context.user_id)
        except ValueError:
            raise AgentHubError(
                "AUTHENTICATION_REQUIRED", "Authentication is required.", 401
            ) from None

    @staticmethod
    def _not_found() -> NoReturn:
        raise AgentHubError("RESOURCE_NOT_FOUND", "Resource was not found.", 404)


__all__ = ["EvaluationDatasetService", "derive_prefix_regression_input", "derive_run_input"]


def derive_run_input(category: str, input_text: str) -> dict[str, str]:
    field = _RUN_INPUT_FIELDS.get(category, "question")
    return {field: input_text}


_SAFE_STEP_FIELDS = (
    "tool_identity",
    "tool_name",
    "logical_action_id",
    "decision_status",
    "execution_status",
    "failure_code",
    "reason",
    "summary",
    "status",
)


def derive_prefix_regression_input(
    *,
    run: AgentRun,
    steps: Sequence[RunStep],
    cutoff_step_index: int | None = None,
    available_actions: Sequence[str] | None = None,
) -> tuple[dict[str, Any], int]:
    """Build a secret-free trajectory-prefix input frozen right before cutoff_step_index."""

    if cutoff_step_index is None:
        first_failed = next(
            (
                step.sequence_number
                for step in steps
                if str(step.status).upper() not in {"SUCCEEDED", "COMPLETED"}
            ),
            None,
        )
        effective_cutoff = (
            first_failed
            if first_failed is not None
            else (steps[-1].sequence_number + 1 if steps else 0)
        )
    else:
        effective_cutoff = cutoff_step_index

    prefix_observations: list[dict[str, Any]] = []
    for step in steps:
        if step.sequence_number >= effective_cutoff:
            break
        entry: dict[str, Any] = {
            "step_index": step.sequence_number,
            "kind": str(step.kind),
            "status": str(step.status),
        }
        metadata = step.safe_metadata if isinstance(step.safe_metadata, Mapping) else {}
        for field_name in _SAFE_STEP_FIELDS:
            value = metadata.get(field_name)
            if isinstance(value, (str, int, float, bool)) and value != "":
                entry[field_name] = value
        prefix_observations.append(entry)

    payload: dict[str, Any] = {
        "prefix_messages": [{"role": "user", "content": run.input_text}],
        "prefix_observations": prefix_observations,
        "cutoff_step_index": effective_cutoff,
        "source_run_id": str(run.id),
    }
    if available_actions:
        payload["available_actions"] = [str(action) for action in available_actions]
    return payload, effective_cutoff
