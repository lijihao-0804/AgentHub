"""V2-6 integration: online sample recording idempotent + deterministic."""

from __future__ import annotations

from uuid import uuid4

import pytest

from packages.evaluation.online import OnlineEvaluationService
from tests.integration.test_m4c_agent_runtime import _seed
from tests.integration.test_m5a_approval_runtime import (  # noqa: F401
    TEST_DATABASE_URL,
)
from tests.integration.test_m5a_approval_runtime import (
    db_factory as _db_factory_fixture,
)
from tests.integration.test_m5a_approval_runtime import (
    migrated_database as _migrated_fixture,
)

db_factory = _db_factory_fixture
migrated_database = _migrated_fixture

pytestmark = [
    pytest.mark.integration,
    pytest.mark.asyncio,
    pytest.mark.skipif(not TEST_DATABASE_URL, reason="isolated PostgreSQL required"),
]


async def test_online_sample_idempotent(db_factory) -> None:
    async with db_factory() as session:
        base = await _seed(session, label=f"v26-{uuid4().hex}")
        ws, user = base["workspace_id"], base["user"].id
        service = OnlineEvaluationService(session)
        policy = await service.create_policy(
            workspace_id=ws,
            created_by=user,
            name=f"online-{uuid4().hex}",
            sample_rate_bps=10000,
            salt="salt",
        )
        await session.commit()
        run_id = uuid4()
        first = await service.record_sample(
            workspace_id=ws, policy_id=policy.id, source_run_id=run_id, thread_id="t1"
        )
        assert first.included is True
        await session.commit()
        again = await service.record_sample(
            workspace_id=ws, policy_id=policy.id, source_run_id=run_id, thread_id="t1"
        )
        assert again.id == first.id  # idempotent per source_run


async def test_online_process_sample_idempotent(db_factory) -> None:
    async with db_factory() as session:
        base = await _seed(session, label=f"v26o-{uuid4().hex}")
        ws, user = base["workspace_id"], base["user"].id
        service = OnlineEvaluationService(session)
        policy = await service.create_policy(
            workspace_id=ws,
            created_by=user,
            name=f"online-{uuid4().hex}",
            sample_rate_bps=10000,
            salt="salt",
        )
        await service.publish_policy(workspace_id=ws, policy_id=policy.id)
        await session.commit()
        sample = await service.record_sample(
            workspace_id=ws, policy_id=policy.id, source_run_id=uuid4(), thread_id="t1"
        )
        observation = {"safety_violation": False, "latency_ms": 42.0}
        scored = await service.process_sample(
            workspace_id=ws,
            sample_id=sample.id,
            observation=observation,
            scorer_ids=["safety_violation", "answer_correctness"],
        )
        assert scored.state == "SCORED"
        assert scored.scores["answer_correctness"]["status"] == "NOT_APPLICABLE"
        await session.commit()
        replay = await service.process_sample(
            workspace_id=ws,
            sample_id=sample.id,
            observation=observation,
            scorer_ids=["safety_violation"],
        )
        assert replay.id == scored.id and replay.scores == scored.scores  # replay no-op


async def test_process_requires_published_and_included(db_factory) -> None:
    from packages.core.errors.exceptions import AgentHubError

    async with db_factory() as session:
        base = await _seed(session, label=f"v26g-{uuid4().hex}")
        ws, user = base["workspace_id"], base["user"].id
        service = OnlineEvaluationService(session)
        draft = await service.create_policy(
            workspace_id=ws,
            created_by=user,
            name=f"draft-{uuid4().hex}",
            sample_rate_bps=10000,
            salt="salt",
        )
        draft_sample = await service.record_sample(
            workspace_id=ws, policy_id=draft.id, source_run_id=uuid4(), thread_id="t1"
        )
        with pytest.raises(AgentHubError) as exc:
            await service.process_sample(
                workspace_id=ws,
                sample_id=draft_sample.id,
                observation={},
                scorer_ids=["safety_violation"],
            )
        assert exc.value.code == "ONLINE_POLICY_NOT_ENABLED"

        zero = await service.create_policy(
            workspace_id=ws,
            created_by=user,
            name=f"zero-{uuid4().hex}",
            sample_rate_bps=0,
            salt="salt",
        )
        await service.publish_policy(workspace_id=ws, policy_id=zero.id)
        zero_sample = await service.record_sample(
            workspace_id=ws, policy_id=zero.id, source_run_id=uuid4(), thread_id="t1"
        )
        assert zero_sample.included is False
        with pytest.raises(AgentHubError) as exc2:
            await service.process_sample(
                workspace_id=ws,
                sample_id=zero_sample.id,
                observation={},
                scorer_ids=["safety_violation"],
            )
        assert exc2.value.code == "ONLINE_SAMPLE_NOT_INCLUDED"


async def test_delayed_terminal_delivery_respects_first_publication(db_factory) -> None:
    from sqlalchemy import func, select

    from packages.agent_runtime.models import AgentRun
    from packages.evaluation.online.models import EvaluationOnlineSample
    from packages.evaluation.online.terminal import observe
    from packages.threads.models import AgentThread

    async with db_factory() as session:
        base = await _seed(session, label=f"late-{uuid4().hex}")
        ws, user = base["workspace_id"], base["user"].id
        version = base["version"]
        thread = AgentThread(
            workspace_id=ws, agent_id=version.agent_id, title="synthetic", created_by=user
        )
        session.add(thread)
        await session.flush()
        service = OnlineEvaluationService(session)
        params = dict(workspace_id=ws, created_by=user, sample_rate_bps=10000, salt="salt")
        draft = await service.create_policy(**params, name="late")
        active = await service.create_policy(**params, name="active", status="PUBLISHED")
        assert draft.published_at is None
        assert active.published_at is not None

        async def finish():
            run = AgentRun(
                workspace_id=ws,
                agent_version_id=version.id,
                thread_id=thread.id,
                input_text="synthetic",
                final_output="ok",
                created_by=user,
                status="SUCCEEDED",
                completed_at=func.clock_timestamp(),
                resolved_spec_hash=version.resolved_spec_hash,
            )
            session.add(run)
            await session.flush()
            return run.id

        earlier = await finish()
        await session.commit()
        # Another publisher commits while this session still holds a cached draft.
        async with db_factory() as publisher:
            published = await OnlineEvaluationService(publisher).publish_policy(
                workspace_id=ws, policy_id=draft.id
            )
            await publisher.commit()
            first_publication = published.published_at
        later = await finish()
        await session.commit()
        await service.publish_policy(workspace_id=ws, policy_id=draft.id)
        await service.publish_policy(workspace_id=ws, policy_id=active.id)
        assert draft.published_at == first_publication
        await session.commit()
        for run_id in (later, earlier, earlier):
            await observe(session, ws, run_id)
        samples = list(
            await session.scalars(
                select(EvaluationOnlineSample).where(EvaluationOnlineSample.workspace_id == ws)
            )
        )
        assert {(s.policy_id, s.source_run_id) for s in samples} == {
            (active.id, earlier),
            (active.id, later),
            (draft.id, later),
        }
        assert len(samples) == 3 and all(s.state == "SCORED" for s in samples)
