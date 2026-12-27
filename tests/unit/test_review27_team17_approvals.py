"""Real HTTP routing with a local, expiring approval identity."""

from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from apps.api.error_handlers import install_error_handlers
from apps.api.routes import approvals as routes
from packages.core.errors.exceptions import AgentHubError
from packages.core.execution_context.models import WorkspaceExecutionContext
from tests.unit.test_rt06_approvals import proposal


@pytest.mark.parametrize("operation", ["approve", "deny", "batch"])
@pytest.mark.parametrize("after", ["same", "logout", "revoked", "user", "org", "first_vote"])
def test_decision_reauthenticates_after_releasing_request_session(monkeypatch, operation, after):
    row = proposal()
    ctx = WorkspaceExecutionContext(
        organization={
            "principal": {"request_id": "r", "trace_id": "t", "user_id": str(uuid4())},
            "org_role": "MEMBER",
            "organization_id": str(uuid4()),
        },
        workspace_id=str(row.workspace_id),
        permissions={"workspace_read", "approve_action"},
    )
    change = ctx.model_dump()
    if after == "user":
        change["organization"]["principal"]["user_id"] = str(uuid4())
    if after == "org":
        change["organization"]["organization_id"] = str(uuid4())
    if after in ("revoked", "first_vote"):
        change["permissions"] = {"workspace_read"}
    next_actor = WorkspaceExecutionContext.model_validate(change)
    seen = []
    active = []

    @asynccontextmanager
    async def sessions():
        assert not active
        active.append(object())
        seen.append(active[0])
        try:
            yield active[0]
        finally:
            active.clear()

    async def principal(request, session):
        assert active == [session]
        if len(seen) == 2 and after == "logout":
            raise AgentHubError("AUTHENTICATION_REQUIRED", "Session ended.", 401)
        return (ctx if len(seen) == 1 else next_actor).organization.principal

    async def workspace(workspace_id, principal, session):
        assert active == [session] and workspace_id == row.workspace_id
        return ctx if len(seen) == 1 else next_actor

    async def resume(context, *, run_id, approval_id):
        assert not active and context is ctx
        assert run_id == row.run_id and approval_id == row.id
        return SimpleNamespace(status="SUCCEEDED")

    service = AsyncMock()
    checkpoint = None if after == "first_vote" else row.id
    service.decide_batch.return_value = ([row], checkpoint, "WAITING_APPROVAL")
    service.list_for_run.return_value = [row]
    runtime = SimpleNamespace(resume=AsyncMock(side_effect=resume))
    monkeypatch.setattr(routes, "get_current_principal", principal)
    monkeypatch.setattr(routes, "get_workspace_context", workspace)
    monkeypatch.setattr(routes, "_approval_service", lambda _: service)
    monkeypatch.setattr(routes, "_agent_run_service", lambda _: runtime)
    app = FastAPI()
    app.state.db_session_factory = sessions
    install_error_handlers(app)
    app.include_router(routes.router)
    url = f"/api/v1/workspaces/{row.workspace_id}/approvals"
    with TestClient(app) as client:
        if operation == "batch":
            response = client.post(
                f"{url}/batch", json={"approval_ids": [str(row.id)], "decision": "APPROVED"}
            )
        else:
            response = client.post(f"{url}/{row.id}/{operation}")
    assert len(seen) == 2 and seen[0] is not seen[1] and not active
    assert response.status_code == {"same": 200, "logout": 401}.get(after, 403)
    if after != "same":
        assert "sensitive" not in response.text and str(row.run_id) not in response.text
    service.decide_batch.assert_awaited_once()
    assert runtime.resume.await_count == int(checkpoint is not None)
