"""IC-13: approval decisions auto-record APPROVAL_FACT evidence for bound eval runs."""

from __future__ import annotations

from uuid import uuid4

import pytest
from sqlalchemy import select

from packages.approvals import ApprovalDecisionStatus, ApprovalService
from packages.evaluation.approval_adapter import ApprovalEvidence
from packages.evaluation.evidence.models import EvaluationEvidenceRecord
from packages.evaluation.policy import (
    EvaluationExecutionPolicy,
    EvaluationExecutionPolicyVersion,
    create_or_get_binding,
    policy_version_hash,
)
from tests.integration.test_delegated_approvals import _fixture, _service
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


async def test_approval_decision_records_evidence(db_factory) -> None:
    base, ctx = await _fixture(db_factory)
    runtime = _service(db_factory)
    prepared = await runtime.prepare_run(
        ctx, agent_version_id=base["version"].id, input_text="approval evidence"
    )
    result = await runtime.execute_prepared_run(ctx, run_id=prepared.id)
    assert result.status == "WAITING_APPROVAL"
    approvals = ApprovalService(db_factory, approval_evidence=ApprovalEvidence())
    rows = await approvals.list_for_run(ctx, prepared.id)
    approval = rows[0]

    experiment_run_id = uuid4()
    async with db_factory() as session:
        ws, user = base["workspace_id"], base["user"].id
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
            session, workspace_id=ws, experiment_run_id=experiment_run_id,
            agent_run_id=prepared.id, policy_version_id=version.id,
        )
        await session.commit()

    eval_ctx = ctx.model_copy(update={"execution_origin": "EVALUATION"})
    await approvals.decide(
        eval_ctx, approval.id, decision=ApprovalDecisionStatus.APPROVED
    )
    async with db_factory() as session:
        records = list(
            await session.scalars(
                select(EvaluationEvidenceRecord).where(
                    EvaluationEvidenceRecord.workspace_id == base["workspace_id"],
                    EvaluationEvidenceRecord.experiment_run_id == experiment_run_id,
                    EvaluationEvidenceRecord.kind == "APPROVAL_FACT",
                )
            )
        )
    assert len(records) == 1
    assert records[0].payload_safe_json["actor_role"] == "HUMAN"
    assert records[0].payload_safe_json["decision"] == "APPROVED"
