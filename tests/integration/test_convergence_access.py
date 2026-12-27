"""TODO03: compare live workspace permissions across original and derived content."""

import os
from io import BytesIO
from uuid import uuid4
from zipfile import ZipFile

import httpx
import pytest

from apps.api.app import create_app
from packages.artifacts.schemas import SUPPORT_HANDOFF
from packages.control_plane.models import WorkspaceMembership
from packages.core.config.settings import Settings
from packages.tools.models import Customer, Ticket
from tests.integration.test_handoff_lifecycle import member
from tests.integration.test_m4c_agent_runtime import _seed
from tests.integration.test_m5a_approval_runtime import db_factory as db_factory
from tests.integration.test_m5a_approval_runtime import migrated_database as migrated_database
from tests.integration.test_thread_history_m3 import _add_exchange, _create_thread
from tests.support.team8_auth import session_token

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(
        not os.environ.get("AGENTHUB_TEST_DATABASE_URL", "").strip(),
        reason="isolated PostgreSQL required",
    ),
]


def _body(response: httpx.Response) -> bytes:
    if response.content.startswith(b"PK\x03\x04"):
        with ZipFile(BytesIO(response.content)) as archive:
            return b"\n".join(archive.read(name) for name in archive.namelist())
    return response.content


@pytest.mark.asyncio
async def test_content_access_after_downgrade_and_across_tenants(db_factory):
    async with db_factory() as session:
        base = await _seed(session, label=uuid4().hex)
        other = await _seed(session, label=uuid4().hex)
    assert base["organization_id"] != other["organization_id"]
    actor, _ = await member(db_factory, base, role="DEVELOPER")
    outsider, _ = await member(db_factory, other, role="DEVELOPER")
    workspace = base["workspace_id"]
    ids = {
        "workspace_id": workspace,
        "agent_id": base["version"].agent_id,
        "version_id": base["version"].id,
        "user_id": actor.id,
    }
    question, answer, subject, closure = (uuid4().hex for _ in range(4))
    thread_id = await _create_thread(db_factory, ids)
    turn_id, _ = await _add_exchange(
        db_factory, ids, thread_id=thread_id, sequence=1, user_input=question, final_output=answer
    )
    async with db_factory() as session:
        customer = Customer(workspace_id=workspace, customer_ref=uuid4().hex, name="Synthetic")
        session.add(customer)
        await session.flush()
        ticket = Ticket(
            workspace_id=workspace, customer_id=customer.id, ticket_ref=uuid4().hex, subject=subject
        )
        session.add(ticket)
        await session.commit()

    settings = Settings(testing=True)
    app = create_app(settings)
    app.state.db_session_factory = db_factory
    prefix = f"/api/v1/workspaces/{workspace}"
    foreign = f"/api/v1/workspaces/{other['workspace_id']}"
    thread = f"/threads/{thread_id}"
    artifacts = f"{thread}/artifacts"
    draft = f"{artifacts}/draft"
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        client.headers["Authorization"] = (
            f"Bearer {await session_token(db_factory, actor.id, settings)}"
        )

        async def read(root, path):
            if path == draft:
                return await client.post(root + path, json={"type": SUPPORT_HANDOFF})
            return await client.get(root + path)

        renamed = await client.patch(prefix + thread, json={"title": question})
        assert renamed.status_code == 200, renamed.text
        # Persist the actual derived title and findings, then exercise all three renderers.
        result = await read(prefix, draft)
        assert result.status_code == 200, result.text
        payload = result.json()
        assert question in payload["title"]
        assert answer in str(payload["content"]["findings"])
        saved = await client.post(
            prefix + artifacts, json={key: payload[key] for key in ("type", "title", "content")}
        )
        assert saved.status_code == 201, saved.text
        artifact = f"/artifacts/{saved.json()['id']}"
        opened = await client.post(prefix + artifact + "/handoff")
        assert opened.status_code == 200, opened.text
        case = f"{prefix}/handoffs/{opened.json()['id']}"
        claimed = await client.post(case + "/claim", json={"expected_version": 1})
        assert claimed.status_code == 200, claimed.text
        closed = await client.post(
            case + "/close",
            json={"expected_version": 2, "reason": closure, "unresolved_items": [answer]},
        )
        assert closed.status_code == 200, closed.text

        content = (question, answer)
        expected = {
            "/threads": (str(thread_id), question),
            thread: (str(thread_id), question),
            f"{thread}/turns": (str(turn_id), *content),
            artifacts: content,
            draft: content,
            artifact: content,
            **{f"{artifact}/export?format={fmt}": content for fmt in ("md", "csv", "docx")},
            f"{artifact}/handoff": (closure, answer),
            f"{thread}/handoffs": (closure, answer),
            f"/support/customers/{customer.id}/tickets": (subject,),
            f"/support/tickets/{ticket.id}": (subject,),
        }
        for path, markers in expected.items():
            response = await read(prefix, path)
            assert response.status_code == 200, path
            body = _body(response)
            assert all(marker.encode() in body for marker in markers), path

        # Keep the token and client warm. Membership must be resolved again on every read.
        async with db_factory() as session:
            membership = await session.get(WorkspaceMembership, (workspace, actor.id))
            membership.role = "VIEWER"
            await session.commit()

        failures = []
        for mode, root in (("viewer", prefix), ("foreign", prefix), ("substituted", foreign)):
            if mode == "foreign":
                client.headers["Authorization"] = (
                    f"Bearer {await session_token(db_factory, outsider.id, settings)}"
                )
                assert (await read(foreign, "/threads")).status_code == 200
            for path in expected:
                response = await read(root, path)
                body = _body(response)
                data = body + repr(response.headers.raw).encode()
                if any(value.encode() in data for value in (*content, subject, closure)):
                    failures.append((mode, path, "content exposed"))
                if mode == "viewer" and path == f"{thread}/turns":
                    assert response.status_code == 200
                    assert [row["id"] for row in response.json()] == [str(turn_id)]
                elif mode == "substituted" and path == "/threads":
                    assert response.status_code == 200 and str(thread_id).encode() not in body
                elif mode == "viewer" and path in ("/threads", thread, artifacts, artifact):
                    assert response.status_code == 200 and str(thread_id).encode() in body
                elif mode == "viewer" and path.endswith(("/handoff", "/handoffs")):
                    assert response.status_code in (200, 403, 404), path
                elif response.status_code not in (403, 404):
                    failures.append((mode, path, response.status_code))
        assert not failures, failures
