from datetime import UTC, datetime
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from pydantic import ValidationError

from apps.api.schemas.handoffs import CloseRequest, HandoffResponse, VersionRequest
from packages.control_plane.models import Workspace
from packages.control_plane.rbac import HANDOFF_HANDLE, WORKSPACE_ADMIN, resolve_permissions
from packages.core.errors.exceptions import AgentHubError
from packages.core.execution_context.models import WorkspaceExecutionContext
from packages.handoffs.models import HandoffCase
from packages.handoffs.service import HandoffService


@pytest.mark.parametrize("version", [True, False, 0, -1, "1", 1.5])
def test_version_is_strict_positive_integer(version):
    with pytest.raises(ValidationError):
        VersionRequest(expected_version=version)


@pytest.mark.parametrize(
    "payload",
    [
        {"reason": " "},
        {"reason": "x" * 4001},
        {"reason": "ok", "unresolved_items": [" "]},
        {"reason": "ok", "unresolved_items": ["x" * 1001]},
        {"reason": "ok", "unresolved_items": ["x"] * 51},
        {"reason": "ok", "status": "CLOSED"},
    ],
)
def test_close_rejects_invalid_content(payload):
    with pytest.raises(ValidationError):
        CloseRequest(expected_version=1, **payload)


def test_close_normalizes_content_and_keeps_unresolved_items():
    result = CloseRequest(
        expected_version=1, reason=" inspected ", unresolved_items=[" uncertain "]
    )
    assert result.reason == "inspected" and result.unresolved_items == ["uncertain"]


def test_handoff_rbac_assign_is_admin_only():
    assert HANDOFF_HANDLE in resolve_permissions("MEMBER", "DEVELOPER")
    assert WORKSPACE_ADMIN not in resolve_permissions("MEMBER", "DEVELOPER")
    assert HANDOFF_HANDLE not in resolve_permissions("MEMBER", "VIEWER")
    assert HANDOFF_HANDLE in resolve_permissions("OWNER", None)


@pytest.fixture
def closed_case():
    workspace = Workspace(id=uuid4(), organization_id=uuid4())
    actor = uuid4()
    # The request began as an owner. Only locked membership reads are current.
    context = WorkspaceExecutionContext(
        workspace_id=str(workspace.id),
        organization={
            "organization_id": str(workspace.organization_id),
            "org_role": "OWNER",
            "principal": {"user_id": str(actor), "request_id": "r", "trace_id": "t"},
        },
        permissions=resolve_permissions("OWNER", None),
    )
    now = datetime.now(UTC)
    row = HandoffCase(
        id=uuid4(),
        workspace_id=workspace.id,
        thread_id=uuid4(),
        source_artifact_id=uuid4(),
        status="CLOSED",
        version=3,
        created_by=actor,
        assignee_id=actor,
        claimed_by=actor,
        closed_by=actor,
        created_at=now,
        updated_at=now,
        claimed_at=now,
        closed_at=now,
        source_hash="a" * 64,
        close_request_hash="b" * 64,
        closure_reason="private-body",
        unresolved_items=["private-summary"],
    )
    session = AsyncMock()
    session.__aenter__.return_value = session
    session.get.return_value = workspace
    return HandoffService(lambda: session), session, context, row


@pytest.mark.asyncio
@pytest.mark.parametrize("detail", [False, True])
@pytest.mark.parametrize(
    "org,role,full",
    [
        ("MEMBER", "VIEWER", False),
        ("MEMBER", "APPROVER", False),
        ("MEMBER", "RECONCILER", False),
        ("MEMBER", "RELEASE_MANAGER", False),
        ("MEMBER", "DEVELOPER", True),
        ("OWNER", None, True),
        ("ADMIN", None, True),
    ],
)
async def test_handoff_projection_uses_current_membership(closed_case, detail, org, role, full):
    service, session, context, row = closed_case
    # Return the fully populated identity even for a restricted query.
    session.scalar.side_effect = [True, org, role, uuid4(), row]
    session.scalars.return_value = [row]
    if detail:
        result = await service.get_for_artifact(context, row.source_artifact_id)
        query = session.scalar.await_args.args[0]
    else:
        [result] = await service.list_for_thread(context, row.thread_id)
        query = session.scalars.await_args.args[0]
    response = HandoffResponse.model_validate(result)
    assert response.status == "CLOSED" and response.id == row.id
    assert response.closure_reason == ("private-body" if full else None)
    assert response.unresolved_items == (["private-summary"] if full else [])
    if not full:
        assert "private-" not in response.model_dump_json()
        assert result.close_request_hash is None
        for column in ("closure_reason", "unresolved_items", "close_request_hash"):
            assert column not in str(query)
    assert row.closure_reason == "private-body" and row.unresolved_items == ["private-summary"]


@pytest.mark.asyncio
@pytest.mark.parametrize("membership", [[False], [True, None, "DEVELOPER"], [True, "MEMBER", None]])
async def test_handoff_read_denies_revoked_access_before_lookup(closed_case, membership):
    service, session, context, row = closed_case
    session.scalar.side_effect = membership
    with pytest.raises(AgentHubError) as denied:
        await service.get_for_artifact(context, row.source_artifact_id)
    assert denied.value.status_code == 403
    assert session.scalar.await_count == len(membership)
