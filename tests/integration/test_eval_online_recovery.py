"""Recovery from omitted publication and dropped Redis delivery (disposable services)."""

import asyncio
import os
import re
from types import SimpleNamespace
from uuid import uuid4

import pytest
from celery import Celery
from sqlalchemy import func, select

from apps.api.routes.evaluation_v2 import publish_online_policy
from packages.agent_runtime.models import AgentRun
from packages.core.errors.exceptions import AgentHubError
from packages.evaluation.online import OnlineEvaluationService, terminal
from packages.evaluation.online.models import EvaluationOnlineSample as Sample
from packages.threads.models import AgentThread
from tests.integration.test_eval_online_v26 import TEST_DATABASE_URL
from tests.integration.test_eval_online_v26 import db_factory as factory_fixture
from tests.integration.test_eval_online_v26 import migrated_database as migration_fixture
from tests.integration.test_m4c_agent_runtime import _seed

db_factory = factory_fixture
migrated_database = migration_fixture
pytestmark = [
    pytest.mark.integration,
    pytest.mark.asyncio,
    pytest.mark.skipif(not TEST_DATABASE_URL, reason="isolated PostgreSQL required"),
]


async def test_loss_and_replay(db_factory, caplog, monkeypatch):
    url = os.environ.get("AGENTHUB_TEST_REDIS_URL", "")
    if not re.fullmatch(r"redis://127\.0\.0\.1:[0-9]{1,5}/[0-9]+", url):
        pytest.skip("disposable loopback Redis required")
    for key in ("CELERY_BROKER_URL", "CELERY_BROKER_READ_URL", "CELERY_BROKER_WRITE_URL"):
        monkeypatch.delenv(key, raising=False)
    async with db_factory() as session:
        base = await _seed(session, label=f"loss-{uuid4().hex}")
        ws, user, version = base["workspace_id"], base["user"].id, base["version"]
        thread = AgentThread(
            workspace_id=ws, agent_id=version.agent_id, title="synthetic", created_by=user
        )
        session.add(thread)
        await session.flush()
        service = OnlineEvaluationService(session)
        params = dict(workspace_id=ws, created_by=user, salt="salt", sample_rate_bps=10000)
        policy = await service.create_policy(**params, name="active")
        marker = "sk-syntheticOnly123456789"

        async def finish():
            run = AgentRun(
                workspace_id=ws,
                agent_version_id=version.id,
                thread_id=thread.id,
                input_text="synthetic",
                final_output=marker,
                created_by=user,
                status="SUCCEEDED",
                completed_at=func.clock_timestamp(),
                resolved_spec_hash=version.resolved_spec_hash,
            )
            session.add(run)
            await session.commit()
            return run.id

        early = await finish()
        with pytest.raises(AgentHubError, match="permission"):
            await publish_online_policy(ws, policy.id, SimpleNamespace(permissions=set()), session)
        await service.publish_policy(workspace_id=ws, policy_id=policy.id)
        await session.commit()
        omitted, dropped = await finish(), await finish()
        await service.create_policy(**params, name="late", status="PUBLISHED")
        await session.commit()

        # Fail before publication, then acknowledge another message without executing it.
        def fail_publication(*args, **kwargs):
            raise ConnectionError(marker)

        broker = SimpleNamespace(send_task=fail_publication)
        assert terminal.enqueue_terminal(broker, ws, omitted)
        async with asyncio.timeout(5):
            while "Online evaluation dispatch failed" not in caplog.text:
                await asyncio.sleep(0.01)
        assert marker not in caplog.text

        queue = f"synthetic-{uuid4().hex}"
        with Celery("loss", broker=url, set_as_current=False) as app:
            app.conf.task_default_queue = queue
            with app.connection_for_read() as connection, connection.SimpleQueue(queue) as inbox:
                assert terminal.enqueue_terminal(app, ws, dropped)
                message = inbox.get(timeout=5)
                assert message.headers["task"] == terminal.ONLINE_TASK
                assert message.payload[:2] == [[str(ws), str(dropped)], {}]
                assert marker not in str(message.payload)
                message.ack()
                inbox.queue.delete()

        async def samples():
            return list(await session.scalars(select(Sample).where(Sample.workspace_id == ws)))

        await terminal.observe(session, ws, early)
        await terminal.observe(session, uuid4(), dropped)
        assert not await samples()
        await session.commit()
        with pytest.raises(ValueError):
            await terminal.reconcile(session, ws, limit=101)
        assert await terminal.reconcile(session, uuid4()) is None
        assert not await samples()
        cursor = await terminal.reconcile(session, ws, limit=1)
        assert cursor and len(await samples()) == 1
        assert await terminal.reconcile(session, ws, after=cursor, limit=1) is None
        rows = await samples()
        assert len(rows) == 2
        assert {s.source_run_id for s in rows} == {omitted, dropped}
        assert all(
            s.policy_id == policy.id
            and s.state == "SCORED"
            and s.scores["possible_secret"]["value"] == 1
            for s in rows
        )
        original = {s.id: s.scores for s in rows}
        assert marker not in str(original) and marker not in caplog.text
        await session.commit()

        async def retry(i):
            async with db_factory() as worker:
                if i % 2:
                    await terminal.observe(worker, ws, dropped)
                else:
                    await terminal.reconcile(worker, ws)

        await asyncio.gather(*(retry(i) for i in range(8)))
        session.expire_all()
        assert {s.id: s.scores for s in await samples()} == original


async def test_page_past_exclusions_and_race_first_delivery(db_factory):
    from datetime import timedelta

    from packages.evaluation.online.sampling import inclusion_bucket

    async with db_factory() as session:
        base = await _seed(session, label=f"page-{uuid4().hex}")
        ws, user, version = base["workspace_id"], base["user"].id, base["version"]
        now = await session.scalar(select(func.clock_timestamp()))
        thread = AgentThread(
            workspace_id=ws, agent_id=version.agent_id, title="synthetic", created_by=user
        )
        session.add(thread)
        await session.flush()
        # Sort a sampled-out policy ahead of a sampled-in policy for the same run.
        salt = "synthetic"
        while inclusion_bucket(salt=salt, workspace_id=str(ws), thread_id=str(thread.id)) == 0:
            salt = uuid4().hex
        ids = sorted([uuid4(), uuid4()], reverse=True)
        for key, rate in zip(ids, (1, 10000), strict=True):
            session.add(
                terminal.Policy(
                    id=key,
                    workspace_id=ws,
                    created_by=user,
                    name=str(key),
                    status="PUBLISHED",
                    published_at=now - timedelta(days=3),
                    salt=salt,
                    sample_rate_bps=rate,
                )
            )
        expired, recent = uuid4(), uuid4()
        for key, age in ((expired, 48), (recent, 1)):
            session.add(
                AgentRun(
                    id=key,
                    workspace_id=ws,
                    agent_version_id=version.id,
                    thread_id=thread.id,
                    input_text="synthetic",
                    created_by=user,
                    status="FAILED",
                    started_at=now - timedelta(hours=age, seconds=1),
                    completed_at=now - timedelta(hours=age),
                    resolved_spec_hash=version.resolved_spec_hash,
                )
            )
        await session.commit()
        cursor = await terminal.reconcile(session, ws, limit=1)
        assert cursor and cursor[1:] == (recent, ids[0])
        query = select(Sample).where(Sample.workspace_id == ws)
        assert await session.scalar(query) is None
        await session.commit()

        async def deliver(index):
            async with db_factory() as worker:
                if index % 2:
                    await terminal.observe(worker, ws, recent)
                else:
                    assert await terminal.reconcile(worker, ws, after=cursor, limit=1) is None

        await asyncio.gather(*(deliver(index) for index in range(8)))
        assert await terminal.reconcile(session, ws, limit=1) is None
        row = (await session.scalars(query)).one()
        assert (row.policy_id, row.source_run_id, row.state) == (ids[1], recent, "SCORED")
        assert row.scores["run_failure"]["value"] == 1
