"""Deployable publishing and Coach API together with a synthetic model transport."""

import asyncio
from uuid import UUID, uuid4

import pytest
from httpx import AsyncClient
from sqlalchemy import func, select

from apps.run_policies import run_policies
from packages.agent_runtime.models import AgentRun
from packages.agent_runtime.runtime import AgentRunService
from packages.memory.models import MemoryExtractionJob
from packages.model_gateway.contracts import (
    ModelResponse,
    ModelStreamEvent,
    ModelStreamEventType,
    ModelUsage,
)
from packages.threads.context import SqlAlchemyThreadContextProvider
from scripts.coach_publish import publish_coach
from tests.integration.test_coach_http import (
    TEST_DATABASE_URL,
    CoachTransport,
    coach_app,
    db_factory,
    migrated_database,
)

__all__ = ["db_factory", "migrated_database"]
pytestmark = [
    pytest.mark.integration,
    pytest.mark.asyncio,
    pytest.mark.skipif(not TEST_DATABASE_URL, reason="isolated PostgreSQL required"),
]


class ClassroomModel:
    answer = "Think about recency."

    def __init__(self):
        self.requests = []

    async def stream_resolved(self, context, plan, request):
        self.requests.append(request)
        answer = self.answer
        yield ModelStreamEvent(ModelStreamEventType.MESSAGE_DELTA, message_delta=answer)
        usage = ModelUsage(input_tokens=8, output_tokens=4, total_tokens=12, cached_tokens=0)
        yield ModelStreamEvent(ModelStreamEventType.USAGE, usage=usage)
        yield ModelStreamEvent(
            ModelStreamEventType.COMPLETED,
            response=ModelResponse(
                content=answer, provider="fake", model="frozen-model-a", usage=usage
            ),
        )


async def classroom(db_factory, monkeypatch):
    app, headers, base = await coach_app(db_factory, monkeypatch)
    legacy = base["version"]
    async with db_factory() as session:
        profile = await session.merge(base["profile"])
        profile.capabilities = {"tool_calling": True, "max_context_tokens": 32_768}
        await session.commit()
        version = await publish_coach(session, app.state.settings, legacy.id)
        assert version.agent_id != legacy.agent_id
        assert version.id != legacy.id
        assert version.resolved_spec["model"]["profile_id"] != str(profile.id)
        assert version.resolved_spec["model"]["max_tokens"] == 3072
        assert version.resolved_spec["model"]["timeout_seconds"] == 42
        assert profile.max_tokens == 256 and profile.timeout_seconds == 5
        repeated = await publish_coach(session, app.state.settings, legacy.id)
        assert repeated.id == version.id
        monkeypatch.setenv("AGENTHUB_COACH_AGENT_ID", str(version.agent_id))
        monkeypatch.setenv("AGENTHUB_COACH_VERSION_ID", str(version.id))
        monkeypatch.setenv("AGENTHUB_COACH_SPEC_HASH", version.resolved_spec_hash)

    model = ClassroomModel()
    app.state.coach_run_service = AgentRunService(
        db_factory,
        model_gateway_factory=lambda _: model,
        thread_context_provider=SqlAlchemyThreadContextProvider(db_factory),
        **run_policies(),
    )
    return AsyncClient(transport=CoachTransport(app=app), base_url="http://test"), headers, model


async def test_pin_published_version_and_fail_closed(db_factory, monkeypatch):
    client, headers, model = await classroom(db_factory, monkeypatch)
    path = f"/api/v1/coach/conversations/{uuid4()}"
    async with client:
        opened = await client.put(path, headers=headers)
        assert opened.status_code == 200, opened.text
        url = path + "/turns/stream"
        payload = {"input_text": "Explain LRU.", "client_token": uuid4().hex}
        response = await client.post(url, headers=headers, json=payload)
        assert response.status_code == 200, response.text
        assert "event: run.completed" in response.text, response.text[-900:]
        run_id = response.headers["x-agenthub-run-id"]
        run = (await client.get(f"{path}/runs/{run_id}", headers=headers)).json()
        assert run["status"] == "SUCCEEDED" and run["total_tokens"] == 12
        assert run["thread_id"] == opened.json()["thread_id"]
        monkeypatch.setenv("AGENTHUB_COACH_SPEC_HASH", "0" * 64)
        payload["client_token"] = uuid4().hex
        assert (await client.post(url, headers=headers, json=payload)).status_code == 503
        assert len(model.requests) == 1
        assert (await client.delete(path, headers=headers)).status_code == 204
        assert (await client.get(f"{path}/runs/{run_id}", headers=headers)).status_code == 404
    async with db_factory() as session:
        assert not await session.scalar(
            select(func.count())
            .select_from(MemoryExtractionJob)
            .where(MemoryExtractionJob.agent_run_id == UUID(run_id))
        )


async def test_revoke_interrupts_active_delivery_and_requests_cancellation(db_factory, monkeypatch):
    client, headers, model = await classroom(db_factory, monkeypatch)
    entered, resume = asyncio.Event(), asyncio.Event()
    original = model.stream_resolved

    async def pause(*args, **kwargs):
        entered.set()
        await resume.wait()
        async for event in original(*args, **kwargs):
            yield event

    monkeypatch.setattr(model, "stream_resolved", pause)
    path = f"/api/v1/coach/conversations/{uuid4()}"
    async with client, asyncio.timeout(20):
        opened = await client.put(path, headers=headers)
        thread_id = UUID(opened.json()["thread_id"])
        task = asyncio.create_task(
            client.post(
                path + "/turns/stream",
                headers=headers,
                json={"input_text": "Explain.", "client_token": uuid4().hex},
            )
        )
        try:
            await entered.wait()
            other = {**headers, "X-Coach-Subject": str(uuid4())}
            assert (await client.delete(path, headers=other)).status_code == 404
            assert (await client.delete(path, headers=headers)).status_code == 204
            async with db_factory() as session:
                status = await session.scalar(
                    select(AgentRun.status).where(AgentRun.thread_id == thread_id)
                )
                assert status in {"CANCEL_REQUESTED", "CANCELLED"}
        finally:
            resume.set()
            response = await task
        assert "Think about recency." not in response.text
        run_id = response.headers["x-agenthub-run-id"]
        assert (await client.get(f"{path}/runs/{run_id}", headers=headers)).status_code == 404
