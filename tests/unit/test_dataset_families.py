from copy import deepcopy
from typing import Any
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from packages.core.canonical.json_hash import canonical_json_hash
from packages.core.errors.exceptions import AgentHubError
from packages.core.execution_context.models import WorkspaceExecutionContext
from packages.evaluation.datasets.families import validate_family_splits
from packages.evaluation.datasets.service import EvaluationDatasetService
from packages.evaluation.datasets.validation import dataset_content_hash
from packages.evaluation.models import (
    EvaluationDatasetItem,
    EvaluationDatasetVersion,
    EvaluationDatasetVersionStatus,
)


def _item(index: int, split: str, **extra: object) -> dict[str, Any]:
    return {
        "case_key": f"case-{index}",
        "ordinal": index,
        "category": "RETRIEVAL",
        "split": split,
        "input": {"query": f"query {index}"},
        "expected": {"relevant_chunk_ids": ["chunk"]},
        "tags": [],
        "source_provenance": {"source_kind": "fixture", "source_id": str(index), **extra},
    }


def test_legacy_hash_preserves_arbitrary_provenance() -> None:
    items = [_item(0, "DEV", metadata={"family_id": 42}), _item(1, "HOLDOUT", family="abc")]
    original = deepcopy(items)
    assert dataset_content_hash(items) == canonical_json_hash(
        {"schema_version": 1, "items": original}
    )
    assert items == original


@pytest.mark.parametrize("value", [None, False, 1, [], {}, "", " \t　"])
def test_invalid_family_id(value: object) -> None:
    with pytest.raises(AgentHubError) as exc:
        validate_family_splits([_item(0, "DEV", family_id=value)])
    assert (exc.value.code, exc.value.status_code) == ("EVALUATION_DATASET_INVALID", 422)


@pytest.mark.parametrize("reverse", [False, True])
def test_partial_family_annotation(reverse: bool) -> None:
    items = [_item(0, "DEV"), _item(1, "DEV", family_id="a")]
    with pytest.raises(AgentHubError) as exc:
        validate_family_splits(items[::-1] if reverse else items)
    assert (exc.value.code, exc.value.status_code) == ("EVALUATION_DATASET_INVALID", 422)


@pytest.mark.parametrize("left,right", [("DEV", "TEST"), ("TEST", "HOLDOUT"), ("DEV", "HOLDOUT")])
def test_normalized_family_cannot_cross_splits(left: str, right: str) -> None:
    items = [_item(0, left, family_id=" Ａß "), _item(1, right, family_id="ass")]
    with pytest.raises(AgentHubError) as exc:
        validate_family_splits(items)
    assert (exc.value.code, exc.value.status_code) == ("EVALUATION_DATASET_INVALID", 422)


@pytest.mark.asyncio
@pytest.mark.parametrize("overlap", [False, True])
async def test_publish_rechecks_preexisting_draft_families(overlap: bool) -> None:
    items = [
        _item(0, "DEV", family_id=" A "),
        _item(1, "DEV", family_id="a"),
        _item(2, "HOLDOUT", family_id="A" if overlap else "b"),
    ]
    # Simulate a draft hashed before family isolation was introduced.
    version = EvaluationDatasetVersion(
        id=uuid4(),
        dataset_id=uuid4(),
        workspace_id=uuid4(),
        schema_version=1,
        status=EvaluationDatasetVersionStatus.DRAFT,
        content_hash=canonical_json_hash({"schema_version": 1, "items": items}),
    )
    session = AsyncMock(spec=AsyncSession)
    session.scalar.return_value = version
    session.scalars.return_value = [EvaluationDatasetItem(**item) for item in items]
    context = WorkspaceExecutionContext.model_construct(
        workspace_id=str(version.workspace_id), permissions=frozenset({"evaluation_manage"})
    )
    publish = EvaluationDatasetService().publish_version(
        session, context=context, dataset_id=version.dataset_id, version_id=version.id
    )
    if overlap:
        with pytest.raises(AgentHubError) as exc:
            await publish
        assert (exc.value.code, exc.value.status_code) == ("EVALUATION_DATASET_INVALID", 422)
        assert version.status == EvaluationDatasetVersionStatus.DRAFT
        assert version.published_at is None
        session.commit.assert_not_awaited()
    else:
        assert (await publish).status == EvaluationDatasetVersionStatus.PUBLISHED
        session.commit.assert_awaited_once()
