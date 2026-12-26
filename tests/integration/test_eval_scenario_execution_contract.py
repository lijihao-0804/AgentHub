"""Check schema-v2 dataset writes against the scripted driver admission rule."""

from uuid import uuid4

import pytest
from sqlalchemy import select

from packages.core.errors.exceptions import AgentHubError
from packages.evaluation.datasets.service import EvaluationDatasetService
from packages.evaluation.datasets.validation import dataset_content_hash
from packages.evaluation.models import EvaluationDatasetItem, EvaluationDatasetVersion
from tests.integration.test_m4c_agent_runtime import _seed
from tests.integration.test_m7a_evaluation_datasets import (
    _manager_context,
    db_factory,
    migrated_database,
    pytestmark,
)
from tests.unit.test_eval_scenario_execution_contract import _scripted_item

__all__ = ["db_factory", "migrated_database", "pytestmark"]


@pytest.mark.asyncio
async def test_unsupported_import_writes_no_version_and_plain_script_can_publish(db_factory):
    async with db_factory() as session:
        base = await _seed(session, label=f"script-import-{uuid4().hex}")
        context = _manager_context(base)
        service = EvaluationDatasetService()
        dataset = await service.create_dataset(session, context=context, name=uuid4().hex)
        item = _scripted_item()
        with pytest.raises(AgentHubError, match="Scripted MULTI_STEP.*execution_contract") as exc:
            await service.create_version(
                session, context=context, dataset_id=dataset.id, items=[item], schema_version=2
            )
        assert (exc.value.code, exc.value.status_code) == ("EVALUATION_DATASET_INVALID", 422)
        version_id = await session.scalar(
            select(EvaluationDatasetVersion.id).where(
                EvaluationDatasetVersion.dataset_id == dataset.id
            )
        )
        assert version_id is None

        del item["expected"]["execution_contract"]
        version = await service.create_version(
            session, context=context, dataset_id=dataset.id, items=[item], schema_version=2
        )
        published = await service.publish_version(
            session, context=context, dataset_id=dataset.id, version_id=version.id
        )
        assert published.status == "PUBLISHED"
        assert published.version_number == 1


@pytest.mark.asyncio
async def test_preexisting_scripted_draft_is_hashable_but_cannot_publish(db_factory):
    async with db_factory() as session:
        base = await _seed(session, label=f"script-draft-{uuid4().hex}")
        context = _manager_context(base)
        service = EvaluationDatasetService()
        dataset = await service.create_dataset(session, context=context, name=uuid4().hex)
        item = _scripted_item()
        # Recreate a previously accepted draft without bypassing the publication check.
        version = EvaluationDatasetVersion(
            workspace_id=dataset.workspace_id,
            dataset_id=dataset.id,
            version_number=1,
            schema_version=2,
            content_hash=dataset_content_hash([item], schema_version=2),
            status="DRAFT",
            created_by=dataset.created_by,
        )
        session.add(version)
        await session.flush()
        session.add(
            EvaluationDatasetItem(
                workspace_id=dataset.workspace_id, dataset_version_id=version.id, **item
            )
        )
        await session.flush()
        with pytest.raises(AgentHubError, match="Scripted MULTI_STEP.*execution_contract") as exc:
            await service.publish_version(
                session, context=context, dataset_id=dataset.id, version_id=version.id
            )
        assert (exc.value.code, exc.value.status_code) == ("EVALUATION_DATASET_INVALID", 422)
        await session.refresh(version)
        assert version.status == "DRAFT" and version.published_at is None
