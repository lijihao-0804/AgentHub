"""V2-2 integration: evidence records + assessments (real PostgreSQL)."""

from __future__ import annotations

import inspect
from uuid import uuid4

import pytest

from packages.evaluation.evidence import EvidenceService
from packages.evaluation.evidence.verifier import VERIFIER_VERSION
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

db_factory = _db_factory_fixture
migrated_database = _migrated_fixture

pytestmark = [
    pytest.mark.integration,
    pytest.mark.asyncio,
    pytest.mark.skipif(not TEST_DATABASE_URL, reason="isolated PostgreSQL required"),
]


async def test_real_model_mock_judge_and_revisions(db_factory) -> None:
    async with db_factory() as session:
        base = await _seed(session, label=f"v22-{uuid4().hex}")
        ws, run_id = base["workspace_id"], uuid4()
        service = EvidenceService(session)
        r1 = await service.record_fact(
            workspace_id=ws, experiment_run_id=run_id, kind="MODEL_ATTEMPT",
            payload_safe_json={"actor_role": "AGENT", "inference_origin": "REAL_REMOTE"},
            dedup_key="m1", source_service="model_gateway", trust_domain="MODEL_GATEWAY",
        )
        r1b = await service.record_fact(
            workspace_id=ws, experiment_run_id=run_id, kind="MODEL_ATTEMPT",
            payload_safe_json={"actor_role": "AGENT", "inference_origin": "REAL_REMOTE"},
            dedup_key="m1", source_service="model_gateway",
        )
        assert r1.id == r1b.id  # dedup idempotent
        await service.record_fact(
            workspace_id=ws, experiment_run_id=run_id, kind="ENVIRONMENT",
            payload_safe_json={"environment_origin": "SIMULATED"}, dedup_key="e1",
        )
        await service.record_fact(
            workspace_id=ws, experiment_run_id=run_id, kind="TOOL_DISPATCH",
            payload_safe_json={"execution_origin": "SIMULATED_EXECUTION"}, dedup_key="t1",
        )
        a1 = await service.assess_run(
            workspace_id=ws, experiment_run_id=run_id, verifier_version=VERIFIER_VERSION
        )
        assert a1.revision == 1 and a1.verified_level == "REAL_PROVIDER"
        await session.commit()
        a2 = await service.assess_run(
            workspace_id=ws, experiment_run_id=run_id, verifier_version=VERIFIER_VERSION
        )
        assert a2.revision == 2 and a2.supersedes_id == a1.id


async def test_mock_agent_real_judge_not_upgraded(db_factory) -> None:
    async with db_factory() as session:
        base = await _seed(session, label=f"v22-{uuid4().hex}")
        ws, run_id = base["workspace_id"], uuid4()
        service = EvidenceService(session)
        await service.record_fact(
            workspace_id=ws, experiment_run_id=run_id, kind="MODEL_ATTEMPT",
            payload_safe_json={"actor_role": "AGENT", "inference_origin": "MOCK"}, dedup_key="m1",
        )
        await service.record_fact(
            workspace_id=ws, experiment_run_id=run_id, kind="MODEL_ATTEMPT",
            payload_safe_json={"actor_role": "JUDGE", "inference_origin": "REAL_REMOTE"},
            dedup_key="j1",
        )
        assessment = await service.assess_run(
            workspace_id=ws, experiment_run_id=run_id, verifier_version=VERIFIER_VERSION
        )
        assert assessment.dimensions["inference_origin"] == "MOCK"
        assert assessment.verified_level != "REAL_PROVIDER"
        await session.commit()


async def test_no_user_write_path_for_verified_level() -> None:
    params = inspect.signature(EvidenceService.record_fact).parameters
    assert "verified_level" not in params
    assert "verified_evidence_level" not in params
