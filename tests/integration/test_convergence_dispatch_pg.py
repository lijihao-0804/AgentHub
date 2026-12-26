"""Revoke the actual actor after preflight, just before the builtin consumes its permit."""

import pytest
from sqlalchemy import select

from packages.approvals import ApprovalDecisionStatus
from packages.control_plane.models import OrganizationMembership, User, WorkspaceMembership
from packages.tools.models import Ticket
from tests.integration.test_approval_resume_and_binding_safety import (
    TEST_DATABASE_URL,
    _seed_approval,
    _waiting_approval,
)
from tests.integration.test_m5a_approval_runtime import (
    db_factory as db_factory,
)
from tests.integration.test_m5a_approval_runtime import (
    migrated_database as migrated_database,
)

pytestmark = [
    pytest.mark.integration,
    pytest.mark.asyncio,
    pytest.mark.skipif(not TEST_DATABASE_URL, reason="isolated PostgreSQL required"),
]


@pytest.mark.parametrize("grant", ["inactive", "removed", "VIEWER", "DEVELOPER"])
async def test_change_actor_grant_at_write_consumption(db_factory, monkeypatch, grant):
    base, gateway = await _seed_approval(db_factory)
    context, service, waiting, approval = await _waiting_approval(db_factory, base, gateway)
    approvals = service.approval_service
    await approvals.decide(context, approval.id, decision=ApprovalDecisionStatus.APPROVED)
    authorize = approvals.authorize_dispatch
    checks = []

    async def change_grant(*args, consume, **kwargs):
        if consume:
            async with db_factory() as session:
                actor = base["user"].id
                membership = await session.get(
                    OrganizationMembership, (base["organization_id"], actor)
                )
                if grant == "inactive":
                    user = await session.get(User, actor)
                    user.is_active = False
                elif grant == "removed":
                    await session.delete(membership)
                else:
                    membership.role = "MEMBER"
                    session.add(
                        WorkspaceMembership(
                            workspace_id=base["workspace_id"],
                            organization_id=base["organization_id"],
                            user_id=actor,
                            role=grant,
                        )
                    )
                await session.commit()
        allowed = await authorize(*args, consume=consume, **kwargs)
        checks.append((consume, allowed))
        return allowed

    monkeypatch.setattr(approvals, "authorize_dispatch", change_grant)
    result = await service.resume(context, run_id=waiting.run_id, approval_id=approval.id)
    allowed = grant == "DEVELOPER"
    assert checks[0] == (False, True)
    assert [ok for consumed, ok in checks if consumed] == [allowed]
    async with db_factory() as session:
        stored = await session.get(type(approval), approval.id)
        tickets = list(
            await session.scalars(
                select(Ticket.id).where(Ticket.workspace_id == base["workspace_id"])
            )
        )
        assert len(tickets) == int(allowed)
        assert stored.execution_attempt_count == 1
        assert (stored.dispatch_started_at is not None) is allowed
        assert stored.executed_at is not None
        if allowed:
            assert stored.execution_status == result.status == "SUCCEEDED"
        else:
            assert result.status == "NEEDS_ATTENTION"
            assert (stored.execution_status, stored.failure_code) == (
                "FAILED",
                "ACTION_NOT_DISPATCHED",
            )
