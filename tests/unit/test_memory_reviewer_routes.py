"""Reviewer memory routes through ASGI, real admission and SQLite-backed partitions."""

from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest
import pytest_asyncio

from apps.api.app import create_app
from apps.api.dependencies import get_db_session
from apps.api.knowledge_dependencies import get_workspace_context
from packages.agent_runtime.frozen import parse_frozen_agent_spec
from packages.agent_runtime.publish import AgentPublishService
from packages.core.config.settings import Settings
from packages.memory.rendering import memory_entry
from packages.memory.selection_policy import apply_memory_selection_policy
from packages.memory.store import SqlAlchemyMemoryStore
from tests.unit.test_agent_publish import _agent, _spec
from tests.unit.test_mem_p1a_governance import OfflineVectors, db  # noqa: F401

pytestmark = pytest.mark.asyncio


@pytest_asyncio.fixture
async def api(db):  # noqa: F811
    app = create_app(Settings(_env_file=None, testing=True))

    async def context():
        return db.context

    async def session():
        return db.adapter

    app.dependency_overrides[get_workspace_context] = context
    app.dependency_overrides[get_db_session] = session
    url = f"http://test/api/v1/workspaces/{db.context.workspace_id}/agents/{db.keys['agent_id']}"
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=url) as client:
        yield client, db


async def test_reviewer_scope_visibility_redaction_and_filters(api):
    client, data = api
    own = data.add("Private 50% preference", kind="PREFERENCE")
    shared = data.add(
        "Team 50% constraint",
        kind="CONSTRAINT",
        owner=None,
        condition="during trips",
        scope_tags=["work"],
        thread_id=uuid4(),
        source_run_id=uuid4(),
        provenance={"evidence": "hidden conversation"},
    )
    other = data.add("another user", owner=uuid4())
    data.add("another workspace", owner=None).workspace_id = uuid4()
    data.add("another agent", owner=None).agent_id = uuid4()
    await data.adapter.flush()
    private = await client.get("memories")
    assert private.status_code == 200, private.text
    assert [item["id"] for item in private.json()["items"]] == [str(own.id)]
    for permission in ("agent_run", "agent_edit"):
        data.context.permissions = {permission}
        both = await client.get("memories", params={"scope": "all"})
        assert both.json()["total"] == 2
        assert {r["id"] for r in both.json()["items"]} == {str(own.id), str(shared.id)}
        assert "hidden conversation" not in both.text and str(other.id) not in both.text
        assert str(shared.thread_id) not in both.text and str(shared.source_run_id) not in both.text
        rows = await client.get(
            "memories",
            params={"scope": "shared", "q": "50%", "kind": "CONSTRAINT", "status": "ACTIVE"},
        )
        (item,) = rows.json()["items"]
        assert item["id"] == str(shared.id) and item["owner_user_id"] is None
        assert item["condition"] == "during trips" and item["scope_tags"] == ["work"]
        assert item["source_run_id"] is item["thread_id"] is None and not item["provenance"]
        assert "content_hash" not in item
        for row in (other, shared):
            for op in ("invalidate", "reactivate"):
                assert (await client.post(f"memories/{row.id}/{op}")).status_code == 404
    assert (await client.get("memories?scope=workspace")).status_code == 422
    data.context.permissions = {"workspace_read"}
    for scope in ("private", "shared", "all"):
        assert (await client.get("memories", params={"scope": scope})).status_code == 403
    assert (await client.post(f"memories/{own.id}/invalidate")).status_code == 403


async def test_manual_governance_round_trip_and_constraint_priority(api):
    client, data = api
    body = {
        "content": "Prefer first class flights",
        "kind": "PREFERENCE",
        "condition": " Business   trips ",
        "scope_tags": [" WORK ", "work"],
        "expires_at": (datetime.now(UTC) + timedelta(days=2)).isoformat(),
    }
    created = await client.post("memories", json=body)
    assert created.status_code == 201, created.text
    row = created.json()
    assert row["condition"] == "Business trips" and row["scope_tags"] == ["work"]
    assert row["owner_user_id"] == data.context.user_id and row["expires_at"]
    assert (
        await client.post("memories", json={**body, "scope_tags": ["family"]})
    ).status_code == 409
    assert (await client.post("memories", json={**body, "owner_user_id": None})).status_code == 422
    assert (await client.post("memories", json={**body, "condition": " "})).status_code == 422
    store = SqlAlchemyMemoryStore(data.factory)
    args = dict(**data.keys, query="flights work", limit=5, include_shared_constraints=True)
    assert not await store.select(**args)
    (selected,) = await store.select(**args, active_scope_tags=("work",))
    assert "Business trips" in memory_entry(selected)["content"]
    rule = data.add("Economy flights only", kind="CONSTRAINT", owner=None, scope_tags=["work"])
    mixed = await store.select(**args, active_scope_tags=("work",))
    assert [m.id for m in mixed] == [rule.id]
    path = f"memories/{row['id']}"
    for action, status in [
        ("invalidate", "INVALIDATED"),
        ("invalidate", "INVALIDATED"),
        ("reactivate", "ACTIVE"),
    ]:
        result = await client.post(f"{path}/{action}")
        assert result.status_code == 200, result.text
        assert result.json()["status"] == status and result.json()["scope_tags"] == ["work"]
    assert (await client.post(f"{path}/reactivate")).status_code == 409


async def test_reviewer_patch_freezes_scope_and_hybrid_policy(api, monkeypatch):
    client, data = api
    now = datetime.now(UTC)
    agent = _agent(
        id=data.keys["agent_id"],
        workspace_id=data.keys["workspace_id"],
        created_at=now,
        updated_at=now,
    )
    monkeypatch.setattr(AgentPublishService, "_load_agent", AsyncMock(return_value=agent))
    monkeypatch.setattr(data.adapter, "refresh", AsyncMock())
    memory = {
        "long_term_memory": True,
        "active_scope_tags": [" Work ", "work"],
        "selection_policy": "hybrid_v1",
    }
    body = {"runtime_config": {"memory": memory}}
    agent_url = str(client.base_url).rstrip("/")
    assert (await client.patch(agent_url, json=body)).status_code == 403
    data.context.permissions = {"agent_edit"}
    result = await client.patch(agent_url, json=body)
    assert result.status_code == 200, result.text
    spec = parse_frozen_agent_spec(_spec(agent), workspace_id=agent.workspace_id)
    frozen = spec.runtime["memory"]
    assert frozen["active_scope_tags"] == ["work"] and frozen["selection_policy"] == "hybrid_v1"
    assert result.json()["runtime_config"]["memory"]["active_scope_tags"] == ["work"]
    memory["selection_policy"] = "unknown"
    assert (await client.patch(agent_url, json=body)).status_code == 422
    memory.update(selection_policy="hybrid_v1", long_term_memory=False)
    assert (await client.patch(agent_url, json=body)).status_code == 422
    target = data.add("Prefer window seats", scope_tags=["work"])
    data.add("Private window note", scope_tags=["home"])
    vectors = OfflineVectors()
    for embedder in (None, vectors):
        selected = await SqlAlchemyMemoryStore(data.factory, embedder=embedder).select(
            **data.keys,
            query="靠窗座位",
            limit=5,
            active_scope_tags=tuple(frozen["active_scope_tags"]),
        )
        accepted = apply_memory_selection_policy(
            selected, query="靠窗座位", policy=frozen["selection_policy"]
        )
        assert [r.id for r in accepted] == ([target.id] if embedder else [])
    assert vectors.seen == [target.content]
