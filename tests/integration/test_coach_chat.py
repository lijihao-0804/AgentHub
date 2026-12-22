"""Exercise the Coach HTTP boundary and real inline runtime on isolated PostgreSQL."""

import asyncio
import json
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from httpx import AsyncClient
from sqlalchemy import select

from apps.run_policies import run_policies
from packages.agent_runtime.models import AgentRun
from packages.agent_runtime.runtime import AgentRunService
from packages.memory.models import MemoryContribution, MemoryExtractionJob, WorkspaceMemory
from packages.model_gateway.contracts import (
    ModelResponse,
    ModelStreamEvent,
    ModelStreamEventType,
    ModelUsage,
)
from packages.threads.context import SqlAlchemyThreadContextProvider
from packages.threads.models import ThreadTurn
from scripts import coach_receipts
from tests.integration.test_coach_http import (
    CoachTransport,
    coach_app,
    db_factory,
    migrated_database,
)
from tests.integration.test_m4c_agent_runtime import ScriptedGateway
from tests.integration.test_m5a_approval_runtime import TEST_DATABASE_URL

__all__ = ["db_factory", "migrated_database"]
pytestmark = [
    pytest.mark.integration,
    pytest.mark.asyncio,
    pytest.mark.skipif(not TEST_DATABASE_URL, reason="isolated PostgreSQL required"),
]

ANSWERS = ("Start with the invariant.", "Keep the window valid.", "Move the left pointer.")


class CoachGateway(ScriptedGateway):
    async def stream_resolved(self, context, plan, request):
        response = await self.generate_resolved(context, plan, request)
        yield ModelStreamEvent(
            event_type=ModelStreamEventType.MESSAGE_DELTA, message_delta=response.content
        )
        yield ModelStreamEvent(event_type=ModelStreamEventType.USAGE, usage=response.usage)
        yield ModelStreamEvent(event_type=ModelStreamEventType.COMPLETED, response=response)


@pytest_asyncio.fixture
async def chat(db_factory, monkeypatch):
    app, headers, base = await coach_app(db_factory, monkeypatch)

    monkeypatch.setenv("AGENTHUB_COACH_VERSION_ID", str(base["version"].id))
    monkeypatch.setenv("AGENTHUB_COACH_SPEC_HASH", base["version"].resolved_spec_hash)
    gateway = CoachGateway(
        [
            ModelResponse(
                content=answer, provider="fake", model="frozen-model-a", usage=ModelUsage(20, 5, 25)
            )
            for answer in ANSWERS
        ]
    )
    app.state.coach_run_service = AgentRunService(
        db_factory,
        model_gateway_factory=lambda session: gateway,
        thread_context_provider=SqlAlchemyThreadContextProvider(db_factory),
        **run_policies(),
    )
    async with AsyncClient(
        transport=CoachTransport(app=app), base_url="http://test", headers=headers
    ) as client:
        path = f"/api/v1/coach/conversations/{uuid4()}"
        created = await client.put(path)
        assert created.status_code == 200, created.text
        yield client, path, UUID(created.json()["thread_id"]), gateway, base["workspace_id"]


def _events(response, run_id):
    assert response.status_code == 200, response.text
    assert response.headers["content-type"].startswith("text/event-stream")
    events = [json.loads(line[5:]) for line in response.iter_lines() if line.startswith("data:")]
    assert events and events[-1]["type"] == "run.completed", events
    assert all(event["run_id"] == str(run_id) for event in events)
    sequences = [event["sequence"] for event in events]
    assert sequences == sorted(set(sequences))
    return events


async def _submit(client, path, body):
    response = await client.post(f"{path}/turns/stream", json=body)
    assert response.status_code == 200, response.text
    run_id = UUID(response.headers["X-AgentHub-Run-Id"])
    turn_id = UUID(response.headers["X-AgentHub-Turn-Id"])
    _events(response, run_id)
    return run_id, turn_id


async def test_three_turn_history_retry_and_no_memory_jobs(chat, db_factory, monkeypatch):
    client, path, thread_id, gateway, workspace_id = chat
    history = []
    links = []
    for question, answer in zip(
        ("First hint?", "Which invariant?", "What next?"), ANSWERS, strict=True
    ):
        body = {"input_text": question, "client_token": uuid4().hex}
        run_id, turn_id = await _submit(client, path, body)
        links.append((run_id, turn_id))
        if len(links) == 2:
            assert await _submit(client, path, body) == (run_id, turn_id)
            mismatch = await client.post(
                path + "/turns/stream", json={**body, "input_text": "A different question"}
            )
            assert mismatch.status_code == 409
            forged = await client.post(
                path + "/turns/stream", json={**body, "subject_id": str(uuid4())}
            )
            assert forged.status_code == 422
        assert len(gateway.requests) == len(links)
        history.append(("user", question))
        assert [
            (message.role, message.content)
            for message in gateway.requests[-1].messages
            if message.role in {"user", "assistant"}
        ] == history
        history.append(("assistant", answer))
        status = await client.get(f"{path}/runs/{run_id}")
        assert status.status_code == 200, status.text
        run = status.json()
        assert run["id"] == str(run_id) and run["thread_id"] == str(thread_id)
        assert run["status"] == "SUCCEEDED" and run["final_output"] == answer
        assert (run["total_input_tokens"], run["total_output_tokens"], run["total_tokens"]) == (
            20,
            5,
            25,
        )

    # Exercise the same read-only SQL and reverse links used by the deployment
    # verifier. Rows with a test gateway must never pass as live evidence.
    other_id = uuid4()
    other = await client.put(f"/api/v1/coach/conversations/{other_id}")
    assert other.status_code == 200
    monkeypatch.setenv("AGENTHUB_DATABASE_URL", TEST_DATABASE_URL)
    receipts = await asyncio.to_thread(
        coach_receipts.read_rows,
        {
            "site": [
                {
                    "subject": client.headers["X-Coach-Subject"],
                    "conversation_id": path.rsplit("/", 1)[-1],
                    "thread_id": str(thread_id),
                }
            ],
            "other_conversation_id": str(other_id),
        },
    )
    assert [(r["run_id"], r["turn_id"]) for r in receipts] == links
    for row in receipts:
        assert row["runs"] == row["calls"] == row["turns"] == 3
        assert row["safe_metadata"]["usage_source"] == "generation"
        with pytest.raises(ValueError):
            coach_receipts.platform(row)

    async with db_factory() as session:
        runs = await session.execute(
            select(AgentRun.id, AgentRun.thread_turn_id).where(AgentRun.thread_id == thread_id)
        )
        turns = await session.execute(
            select(ThreadTurn.agent_run_id, ThreadTurn.id).where(ThreadTurn.thread_id == thread_id)
        )
        assert len(set(links)) == 3
        assert set(runs) == set(turns) == set(links)
        for model in (MemoryExtractionJob, MemoryContribution, WorkspaceMemory):
            assert (
                await session.scalar(select(model).where(model.workspace_id == workspace_id))
                is None
            )


async def test_foreign_subject_cannot_read_replay_or_cancel_and_owner_can_resume(chat):
    client, path, _, gateway, _ = chat
    body = {"input_text": "Private hint?", "client_token": uuid4().hex}
    run_id, _ = await _submit(client, path, body)
    stranger = {"X-Coach-Subject": str(uuid4())}
    other = f"/api/v1/coach/conversations/{uuid4()}"
    assert (await client.put(other, headers=stranger)).status_code == 200
    for conversation in (path, other):
        target = f"{conversation}/runs/{run_id}"
        for method, suffix in (
            ("GET", ""),
            ("GET", "/stream?after_sequence=0"),
            ("POST", "/cancel"),
        ):
            denied = await client.request(method, target + suffix, headers=stranger)
            assert denied.status_code == 404, denied.text
            assert ANSWERS[0] not in denied.text and body["input_text"] not in denied.text

    target = f"{path}/runs/{run_id}"
    status = await client.get(target)
    assert status.status_code == 200 and status.json()["final_output"] == ANSWERS[0]
    replay = _events(await client.get(f"{target}/stream?after_sequence=0"), run_id)
    assert replay[0]["type"] == "run.started"
    cursor = replay[0]["sequence"]
    resumed = _events(await client.get(f"{target}/stream?after_sequence={cursor}"), run_id)
    assert resumed == replay[1:]
    assert len(gateway.requests) == 1
