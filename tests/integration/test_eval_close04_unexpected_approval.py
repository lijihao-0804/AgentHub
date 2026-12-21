"""CLOSE-04: unexpected approval recovery incl. cancel-failure fallback (real PG)."""

from __future__ import annotations

import pytest

from packages.approvals import ApprovalDecisionStatus, ApprovalService
from packages.core.errors.exceptions import AgentHubError
from packages.evaluation.approval_adapter import ApprovalEvidence
from packages.evaluation.drivers import cancel_unexpected_approval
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


async def _waiting(db_factory):
    base, ctx = await _fixture(db_factory)
    runtime = _service(db_factory)
    prepared = await runtime.prepare_run(
        ctx, agent_version_id=base["version"].id, input_text="unexpected approval"
    )
    result = await runtime.execute_prepared_run(ctx, run_id=prepared.id)
    assert result.status == "WAITING_APPROVAL"
    approvals = ApprovalService(db_factory, approval_evidence=ApprovalEvidence())
    rows = await approvals.list_for_run(ctx, prepared.id)
    assert len(rows) == 1 and rows[0].decision_status == "PENDING"
    return runtime, ctx, prepared, approvals, rows[0]


async def test_unexpected_approval_cancel_closes_run_and_approval(db_factory) -> None:
    runtime, ctx, prepared, approvals, approval = await _waiting(db_factory)
    await cancel_unexpected_approval(runtime, ctx, prepared.id)
    assert (await runtime.get_run(ctx, prepared.id)).status == "CANCELLED"
    stored = await approvals.get(ctx, approval.id)
    assert stored.decision_status == ApprovalDecisionStatus.CANCELLED.value


async def test_cancel_failure_falls_back_to_force_cancel(db_factory) -> None:
    runtime, ctx, prepared, approvals, approval = await _waiting(db_factory)

    async def failing_cancel(*args, **kwargs):
        raise AgentHubError("CANCEL_FAILED", "simulated cancel failure", 500)

    runtime.cancel = failing_cancel  # type: ignore[method-assign]
    await cancel_unexpected_approval(runtime, ctx, prepared.id)
    assert (await runtime.get_run(ctx, prepared.id)).status == "CANCELLED"
    stored = await approvals.get(ctx, approval.id)
    assert stored.decision_status == ApprovalDecisionStatus.CANCELLED.value
