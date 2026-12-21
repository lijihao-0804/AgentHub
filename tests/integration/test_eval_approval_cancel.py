"""FIX-10: unified Runtime.cancel must close pending approvals atomically."""

from __future__ import annotations

import pytest

from packages.approvals import ApprovalDecisionStatus, ApprovalService
from packages.evaluation.approval_adapter import ApprovalEvidence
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


async def test_fix10_runtime_cancel_closes_pending_approval(db_factory) -> None:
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

    # The exact unified entry point FIX-10 relies on: cancels the run AND its pending
    # approvals in one transaction, leaving no dangling PENDING approval / WAITING run.
    await runtime.cancel(ctx, run_id=prepared.id)

    stored_run = await runtime.get_run(ctx, prepared.id)
    assert stored_run.status == "CANCELLED"
    stored = await approvals.get(ctx, rows[0].id)
    assert stored.decision_status == ApprovalDecisionStatus.CANCELLED.value
