"""Review 27 group 17: execute the actual artifact and handoff SQL on synthetic rows."""

from uuid import uuid4

import pytest
from sqlalchemy import select

from packages.artifacts.models import Artifact
from packages.artifacts.service import ArtifactService
from packages.control_plane.rbac import WORKSPACE_ADMIN
from packages.core.errors.exceptions import AgentHubError
from packages.handoffs.models import HandoffCase
from tests.unit.test_convergence_handoff_scope import cases as cases
from tests.unit.test_support_access import records as records

pytestmark = pytest.mark.asyncio


@pytest.mark.parametrize(
    "status,code,scope,visible",
    [
        ("SUCCEEDED", None, "matching", True),
        ("NEEDS_ATTENTION", "UNKNOWN_OUTCOME", "matching", True),
        ("NEEDS_ATTENTION", None, "matching", False),
        ("RUNNING", None, "matching", False),
        ("WAITING_APPROVAL", None, "matching", False),
        ("FAILED", None, "matching", False),
        ("CANCELLED", None, "matching", False),
        ("CANCEL_REQUESTED", None, "matching", False),
        ("SUCCEEDED", None, "foreign_thread", False),
        ("SUCCEEDED", None, "foreign_workspace", False),
        ("SUCCEEDED", None, "missing", False),
    ],
)
async def test_run_source_requires_visible_matching_evidence(cases, status, code, scope, visible):
    service, ctx, db, _, source = cases
    sql = db.connection().exec_driver_sql
    sql("CREATE TABLE agent_runs (id, workspace_id, thread_id, status, failure_code)")
    source.run_id = uuid4()
    db.flush()
    if scope != "missing":
        sql(
            "INSERT INTO agent_runs VALUES (?,?,?,?,?)",
            (
                source.run_id.hex,
                (uuid4() if scope == "foreign_workspace" else source.workspace_id).hex,
                (uuid4() if scope == "foreign_thread" else source.thread_id).hex,
                status,
                code,
            ),
        )
    artifacts = ArtifactService(service.session_factory)
    listed = await artifacts.list_for_thread(ctx, source.thread_id)
    assert [a.id for a in listed] == ([source.id] if visible else [])
    if visible:
        assert (await artifacts.get(ctx, source.id)).id == source.id
        assert (await service.open(ctx, source.id)).source_artifact_id == source.id
    else:
        for call in (artifacts.get(ctx, source.id), service.open(ctx, source.id)):
            with pytest.raises(AgentHubError) as missing:
                await call
            assert missing.value.status_code == 404
        assert db.scalar(select(HandoffCase.id)) is None
    assert db.get(Artifact, source.id) is not None


@pytest.mark.parametrize(
    "owner,admin,run,revoked,expected",
    [
        (True, False, False, False, None),
        (False, False, False, False, 403),
        (False, True, False, False, None),
        (True, False, True, False, 409),
        (False, True, True, False, 409),
        (True, False, False, True, 403),
    ],
)
async def test_delete_retains_run_evidence(cases, records, owner, admin, run, revoked, expected):
    service, ctx, db, _, source = cases
    session, _, user, org, _ = records
    session.delete.side_effect = db.delete
    if not owner:
        source.created_by = uuid4()
    if admin:
        org.role = "ADMIN"
        ctx = ctx.model_copy(update={"permissions": ctx.permissions | {WORKSPACE_ADMIN}})
    if revoked:
        user.is_active = False
    if run:
        source.run_id = uuid4()
    db.flush()
    operation = ArtifactService(service.session_factory).delete(ctx, source.id)
    if expected is None:
        await operation
        assert db.scalar(select(Artifact.id)) is None
    else:
        with pytest.raises(AgentHubError) as rejected:
            await operation
        assert rejected.value.status_code == expected
        session.delete.assert_not_awaited()
        assert db.scalar(select(Artifact.id)) == source.id


@pytest.mark.parametrize(
    "status,other,expected",
    [
        ("OPEN", False, 409),
        ("ASSIGNED", False, 409),
        ("ASSIGNED", True, 403),
        ("IN_PROGRESS", True, 403),
    ],
)
async def test_unclaimed_state_and_wrong_handler_are_distinct(cases, status, other, expected):
    service, ctx, db, _, source = cases
    row = await service.open(ctx, source.id)
    row.status = status
    if status != "OPEN":
        row.assignee_id = uuid4() if other else source.created_by
    if status == "IN_PROGRESS":
        row.claimed_by = row.assignee_id
    db.flush()
    with pytest.raises(AgentHubError) as rejected:
        await service.close(ctx, row.id, expected_version=1, reason="review", unresolved_items=[])
    assert rejected.value.status_code == expected
    assert row.status == status and row.version == 1
    assert service.audit.call_count == 1
