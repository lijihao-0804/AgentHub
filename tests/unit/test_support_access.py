from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from packages.control_plane.models import (
    OrganizationMembership,
    User,
    Workspace,
    WorkspaceMembership,
)
from packages.control_plane.rbac import DEVELOPER_PERMISSIONS, VIEWER_PERMISSIONS
from packages.core.errors.exceptions import AgentHubError
from packages.core.execution_context.models import WorkspaceExecutionContext
from packages.model_gateway.contracts import ModelResponse
from packages.support import service
from packages.support.reply_truthfulness_guard import SupportReplyTruthfulnessGuard
from packages.support.structured_state import StructuredSupportState, SupportStateIdentityError
from packages.tools.models import Customer


@pytest.fixture
def records():
    engine = create_engine("sqlite://")
    for model in (User, Workspace, OrganizationMembership, WorkspaceMembership, Customer):
        model.__table__.create(engine)
    actor, org, workspace, other = (uuid4() for _ in range(4))
    context = WorkspaceExecutionContext(
        workspace_id=str(workspace),
        workspace_role="DEVELOPER",
        permissions=DEVELOPER_PERMISSIONS,
        organization={
            "organization_id": str(org),
            "org_role": "MEMBER",
            "principal": {"user_id": str(actor), "request_id": "r", "trace_id": "t"},
        },
    )
    with Session(engine) as db:
        user = User(
            id=actor, email="a@test", normalized_email="a@test", password_hash="-", is_active=True
        )
        member = OrganizationMembership(organization_id=org, user_id=actor, role="MEMBER")
        local = WorkspaceMembership(
            workspace_id=workspace, organization_id=org, user_id=actor, role="DEVELOPER"
        )
        db.add_all([user, member, local])
        for wid, name in ((workspace, "local"), (other, "foreign")):
            db.add(Workspace(id=wid, organization_id=org, name=name))
            db.add(Customer(workspace_id=wid, customer_ref="shared", name=name))
        db.flush()
        session = AsyncMock()
        for method in ("scalar", "scalars", "execute"):
            getattr(session, method).side_effect = getattr(db, method)
        yield session, context, user, member, local
    engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("role", ["VIEWER", "APPROVER", "RECONCILER", "RELEASE_MANAGER"])
async def test_stale_developer_cannot_read_or_mutate_support_records(records, role):
    session, context, _, _, local = records
    local.role = role
    for operation in (
        service.list_customers(session, context, q="", limit=5, offset=0),
        service.list_tickets(session, context, uuid4(), limit=5, offset=0),
        service.ticket_detail(session, context, uuid4()),
        service.change_status(session, context, uuid4(), expected_version=1, status="CLOSED"),
        service.register_customer(session, context, customer_ref="x", name="x", email=None),
    ):
        with pytest.raises(AgentHubError) as denied:
            await operation
        assert denied.value.status_code == 403
    session.commit.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("field", ["organization_id", "user_id"])
async def test_stale_context_cannot_cross_identity(records, field):
    session, context, _, _, _ = records
    data = context.model_dump()
    target = data["organization"]
    if field == "user_id":
        target = target["principal"]
    target[field] = str(uuid4())
    with pytest.raises(AgentHubError) as denied:
        await service.list_customers(
            session, WorkspaceExecutionContext.model_validate(data), q="", limit=5, offset=0
        )
    assert denied.value.status_code == 403


@pytest.mark.asyncio
@pytest.mark.parametrize("role", ["MEMBER", "ADMIN", "OWNER"])
async def test_support_reader_scoped_to_workspace_and_active_identity(records, role):
    session, context, user, member, local = records
    member.role = role
    if role != "MEMBER":
        local.role = "VIEWER"
    page = await service.list_customers(session, context, q="shared", limit=5, offset=0)
    assert page["total"] == 1
    assert [item.name for item in page["items"]] == ["local"]
    with pytest.raises(AgentHubError, match="permission"):
        await service.ticket_detail(
            session, context.model_copy(update={"permissions": VIEWER_PERMISSIONS}), uuid4()
        )
    user.is_active = False
    with pytest.raises(AgentHubError, match="permission"):
        await service.list_customers(session, context, q="", limit=5, offset=0)


def _state():
    state = StructuredSupportState(case_id="case", workspace_id="ws", expose_issue_dimensions=True)
    state.bind_verified_customer(
        {"customer_id": "a", "customer_ref": "A"}, [{"customer_id": "a", "order_id": "o"}]
    )
    state.observe_action_result(
        run_id="r",
        tool_identity="create_ticket",
        status="SUCCEEDED",
        arguments={"customer_ref": "A", "order_id": "o", "subject": "local"},
        data={"ticket_ref": "TK-1", "status": "OPEN"},
    )
    return state


@pytest.mark.parametrize("tool", ["query_customer", "query_tickets"])
@pytest.mark.parametrize("level", ["envelope", "row"])
def test_conflicting_owner_never_reaches_prompt_or_reply_summary(tool, level):
    state = _state()
    row = {"ticket_ref": "TK-2", "order_id": "o", "subject": "foreign", "status": "OPEN"}
    data = {"tickets": [row]}
    if level == "envelope":
        data["customer_id"] = "b"
    else:
        row["customer_ref"] = "B"
    state.observe_tool_result(
        run_id="r",
        tool_identity=tool,
        arguments={"customer_ref": "A"},
        status="SUCCEEDED",
        data=data,
    )
    reply = ModelResponse(content="TK-1", provider="fake", model="fake")
    assert SupportReplyTruthfulnessGuard(state)(reply) == reply
    assert "foreign" not in state.render_system_message().content
    assert "foreign" not in str(state.to_dict())


@pytest.mark.parametrize("field", ["known_orders", "existing_tickets", "created_tickets"])
def test_restore_rejects_conflicting_customer(field):
    payload = _state().to_dict()
    payload[field][0]["customer_id"] = "b"
    with pytest.raises(SupportStateIdentityError):
        StructuredSupportState.from_dict(payload)
