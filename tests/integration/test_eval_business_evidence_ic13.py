"""IC-13: business verifier records BUSINESS_ASSERTION evidence for bound eval runs."""

from __future__ import annotations

from uuid import uuid4

import pytest
from sqlalchemy import select, update

from apps.run_policies import run_policies
from packages.agent_runtime.models import AgentRun
from packages.agent_runtime.runtime import AgentRunService
from packages.evaluation.business import SupportPostcondition, inspect_support_outcome
from packages.evaluation.evidence.models import EvaluationEvidenceRecord
from packages.evaluation.policy import (
    EvaluationExecutionPolicy,
    EvaluationExecutionPolicyVersion,
    create_or_get_binding,
    policy_version_hash,
)
from packages.tools.models import Customer, Ticket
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


async def test_business_assertion_records_evidence(db_factory) -> None:
    async with db_factory() as session:
        base = await _seed(session, label=f"ic13b-{uuid4().hex}")
        ws, user = base["workspace_id"], base["user"].id
        customer = Customer(
            workspace_id=ws, customer_ref=f"cust-{uuid4().hex}", name="Customer"
        )
        session.add(customer)
        await session.flush()
        action_key = f"scenario-{uuid4().hex}"
        ticket = Ticket(
            workspace_id=ws,
            customer_id=customer.id,
            ticket_ref=f"T-{uuid4().hex[:12].upper()}",
            subject="help",
            idempotency_key=action_key,
            status="OPEN",
            metadata_json={},
        )
        session.add(ticket)
        run = await AgentRunService(db_factory, **run_policies()).prepare_run(
            base["context"], agent_version_id=base["version"].id, input_text="support"
        )
        run.status = "SUCCEEDED"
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
        await session.flush()
        await session.execute(
            update(AgentRun).where(AgentRun.id == run.id).values(status="SUCCEEDED")
        )
        await session.commit()
        ctx = base["context"].model_copy(
            update={
                "execution_origin": "EVALUATION",
                "permissions": base["context"].permissions | {"evaluation_run"},
            }
        )
        condition = SupportPostcondition(
            workspace_id=ws,
            customer_id=customer.id,
            action_keys=(action_key,),
            expected_ticket_count=1,
        )
        result = await inspect_support_outcome(session, ctx, condition, run_id=run.id)
        assert result["success"] is True, result
        await session.commit()
        records = list(
            await session.scalars(
                select(EvaluationEvidenceRecord).where(
                    EvaluationEvidenceRecord.workspace_id == ws,
                    EvaluationEvidenceRecord.kind == "BUSINESS_ASSERTION",
                )
            )
        )
    assert records and records[0].payload_safe_json["success"] is True
