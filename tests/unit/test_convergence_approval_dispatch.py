"""Dispatch must use live Run actor grants, even after a successful preflight."""

from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from sqlalchemy.dialects.postgresql import dialect

from packages.control_plane.rbac import ORGANIZATION_ADMIN_PERMISSIONS
from tests.unit.test_arch_approval_receipts import case as case

pytestmark = pytest.mark.asyncio


async def _consume(case):
    return await case.svc.authorize_dispatch(
        case.ctx, case.row, run_id=case.run.id, owner="worker", consume=True
    )


@pytest.mark.parametrize(
    "roles,delegated,allowed",
    [
        ([None], False, False),
        (["MEMBER", None], False, False),
        (["MEMBER", "VIEWER"], False, False),
        (["MEMBER", "APPROVER"], False, False),
        (["MEMBER", "DEVELOPER"], False, True),
        (["MEMBER", "DEVELOPER"], True, False),
        (["ADMIN"], True, True),
        (["OWNER"], False, True),
    ],
)
async def test_grants_locked_at_consumption_after_preflight(case, roles, delegated, allowed):
    case.ctx.permissions = ORGANIZATION_ADMIN_PERMISSIONS
    case.row.decision_source = "DELEGATED" if delegated else "HUMAN"
    case.row.decided_by = case.run.created_by if delegated else uuid4()
    case.session.scalar.side_effect = [case.run, case.row, None]
    assert await case.svc.authorize_dispatch(
        case.ctx, case.row, run_id=case.run.id, owner="worker", consume=False
    )
    case.session.scalar.side_effect = [case.run, case.row, None, *roles]
    assert await _consume(case) is allowed
    calls = case.session.scalar.await_args_list
    grants = [call.args[0].compile(dialect=dialect()) for call in calls[6:]]
    assert len(grants) == len(roles)
    assert "users.is_active IS true" in str(grants[0])
    for grant in grants:
        assert "FOR SHARE" in str(grant)
        assert case.run.created_by in grant.params.values()
        assert case.run.workspace_id in grant.params.values()
    assert (case.row.dispatch_started_at is not None) is allowed
    if not allowed:
        assert case.row.execution_status == "FAILED"
        assert case.row.failure_code == "ACTION_NOT_DISPATCHED"
        assert case.row.executed_at is not None
    case.session.commit.assert_awaited_once()


async def test_approver_cannot_replace_original_actor(case):
    case.ctx.user_id = str(uuid4())
    case.ctx.permissions = ORGANIZATION_ADMIN_PERMISSIONS
    case.session.scalar.side_effect = [case.run, case.row, None, "OWNER"]
    assert not await _consume(case)
    assert case.row.execution_status == "CLAIMED" and case.row.dispatch_started_at is None
    case.session.commit.assert_not_awaited()


@pytest.mark.parametrize("role", ["OWNER", None])
async def test_expiry_during_permission_lock_cannot_send_or_retire(case, role):
    case.ctx.permissions = ORGANIZATION_ADMIN_PERMISSIONS

    def reads():
        yield case.run
        yield case.row
        yield None
        case.run.execution_lease_expires_at = datetime.now(UTC) - timedelta(seconds=1)
        yield role

    case.session.scalar.side_effect = reads()
    assert not await _consume(case)
    assert case.row.execution_status == "CLAIMED"
    assert case.row.dispatch_started_at is case.row.executed_at is None
    case.session.commit.assert_not_awaited()


async def test_live_grants_cannot_expand_restricted_invocation(case):
    case.ctx.permissions = ORGANIZATION_ADMIN_PERMISSIONS - {"tool_run"}
    case.session.scalar.side_effect = [case.run, case.row, None, "OWNER"]
    assert not await _consume(case)
    assert case.row.failure_code == "ACTION_NOT_DISPATCHED"


async def test_grant_lookup_failure_cannot_authorize_or_fabricate_a_receipt(case):
    case.ctx.permissions = ORGANIZATION_ADMIN_PERMISSIONS
    case.session.scalar.side_effect = [case.run, case.row, None, TimeoutError()]
    with pytest.raises(TimeoutError):
        await _consume(case)
    assert case.row.execution_status == "CLAIMED"
    assert case.row.dispatch_started_at is case.row.executed_at is None
    case.session.commit.assert_not_awaited()
