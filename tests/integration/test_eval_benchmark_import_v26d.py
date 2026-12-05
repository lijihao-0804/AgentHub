"""V2-6d: benchmark adapters produce formal DatasetVersion items with provenance."""

from __future__ import annotations

from uuid import uuid4

import pytest
from sqlalchemy import select

from packages.evaluation.benchmarks.importing import dataset_items_from_benchmark
from packages.evaluation.models import EvaluationDatasetItem
from packages.evaluation.service import EvaluationDatasetService
from tests.integration.test_m4c_agent_runtime import _seed
from tests.integration.test_m5a_approval_runtime import (  # noqa: F401
    TEST_DATABASE_URL,
)
from tests.integration.test_m5a_approval_runtime import (
    db_factory as _db_factory_fixture,
)
from tests.integration.test_m5a_approval_runtime import (
    migrated_database as _migrated_fixture,
)
from tests.integration.test_m7b_experiments import _manager_context

db_factory = _db_factory_fixture
migrated_database = _migrated_fixture

pytestmark = [
    pytest.mark.integration,
    pytest.mark.asyncio,
    pytest.mark.skipif(not TEST_DATABASE_URL, reason="isolated PostgreSQL required"),
]


async def test_benchmark_records_publish_as_dataset_version(db_factory) -> None:
    bfcl_items = dataset_items_from_benchmark(
        "bfcl",
        [
            {
                "id": "1",
                "prompt": "weather?",
                "expected_tool": "get_weather",
                "expected_arguments": {"city": "Paris"},
            }
        ],
    )
    scifact_items = dataset_items_from_benchmark(
        "scifact", [{"id": "2", "claim": "water is wet", "label": "SUPPORT"}]
    )
    for index, item in enumerate(scifact_items, start=len(bfcl_items)):
        item["ordinal"] = index
    assert bfcl_items[0]["category"] == "TOOL"
    assert bfcl_items[0]["expected"]["arguments"] == {"city": "Paris"}
    assert bfcl_items[0]["source_provenance"]["license"] == "Apache-2.0"
    assert scifact_items[0]["category"] == "FACT_VERIFICATION"
    assert scifact_items[0]["expected"] == {"label": "SUPPORT"}

    async with db_factory() as session:
        base = await _seed(session, label=f"bench-{uuid4().hex}")
        context = _manager_context(base)
        service = EvaluationDatasetService()
        dataset = await service.create_dataset(
            session, context=context, name=f"bench-{uuid4().hex}"
        )
        version = await service.create_version(
            session,
            context=context,
            dataset_id=dataset.id,
            items=[*bfcl_items, *scifact_items],
        )
        assert version.id is not None
        stored = list(
            await session.scalars(
                select(EvaluationDatasetItem).where(
                    EvaluationDatasetItem.workspace_id == base["workspace_id"],
                    EvaluationDatasetItem.dataset_version_id == version.id,
                )
            )
        )
    assert len(stored) == 2
    benchmarks = {row.source_provenance["benchmark_source"] for row in stored}
    assert benchmarks == {"bfcl", "scifact"}
