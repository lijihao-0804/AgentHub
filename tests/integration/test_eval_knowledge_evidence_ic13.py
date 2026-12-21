"""IC-13: knowledge retrieval records KNOWLEDGE_FACT evidence for bound eval runs."""

from __future__ import annotations

from uuid import uuid4

import pytest
from sqlalchemy import select

from apps.run_policies import run_policies
from packages.evaluation.evidence.collector import record_knowledge_fact
from packages.evaluation.evidence.models import EvaluationEvidenceRecord
from packages.evaluation.policy import (
    EvaluationExecutionPolicy,
    EvaluationExecutionPolicyVersion,
    create_or_get_binding,
    policy_version_hash,
)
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


async def test_knowledge_fact_recorded(db_factory) -> None:
    async with db_factory() as session:
        base = await _seed(session, label=f"ic13k-{uuid4().hex}")
        ws, user = base["workspace_id"], base["user"].id
        from packages.agent_runtime.runtime import AgentRunService

        run = await AgentRunService(db_factory, **run_policies()).prepare_run(
            base["context"], agent_version_id=base["version"].id, input_text="q"
        )
        policy = EvaluationExecutionPolicy(
            workspace_id=ws, name=f"pol-{uuid4().hex}", created_by=user
        )
        session.add(policy)
        await session.flush()
        payload = {"mode": "READ_ONLY", "tool_rules": {}, "limits": {}}
        version = EvaluationExecutionPolicyVersion(
            workspace_id=ws, policy_id=policy.id, revision=1, mode="READ_ONLY",
            policy_hash=policy_version_hash(payload), status="PUBLISHED", created_by=user,
        )
        session.add(version)
        await session.flush()
        await create_or_get_binding(
            session, workspace_id=ws, experiment_run_id=uuid4(),
            agent_run_id=run.id, policy_version_id=version.id,
        )
        recorded = await record_knowledge_fact(
            session,
            workspace_id=ws,
            agent_run_id=run.id,
            tool_identity="search_knowledge",
            result_count=3,
        )
        assert recorded is True
        await session.commit()
        record = await session.scalar(
            select(EvaluationEvidenceRecord).where(
                EvaluationEvidenceRecord.workspace_id == ws,
                EvaluationEvidenceRecord.kind == "KNOWLEDGE_FACT",
            )
        )
    assert record is not None and record.payload_safe_json["result_count"] == 3
