"""Published policy, real HTTP turns and database receipts, scripted provider only."""

from datetime import timedelta
from uuid import UUID, uuid4

import httpx
import pytest
from sqlalchemy import func, select

from apps.api.app import create_app
from apps.run_policies import run_policies
from packages.agent_runtime.runtime import AgentRunService
from packages.core.config.settings import Settings
from packages.evaluation.online import OnlineEvaluationService, inclusion_bucket, terminal
from packages.evaluation.online.models import EvaluationOnlineSample as Sample
from packages.feedback.coverage import online_coverage
from packages.threads.context import SqlAlchemyThreadContextProvider
from packages.threads.models import AgentThread
from tests.integration.test_coach_chat import (
    _submit,
    chat,
    db_factory,
    migrated_database,
    pytestmark,
)
from tests.support.team8_auth import session_token

__all__ = ["chat", "db_factory", "migrated_database", "pytestmark"]


async def test_terminal_receipt_repair_and_coach_revocation(chat, db_factory, monkeypatch):
    coach, path, thread, gateway, ws = chat
    async with db_factory() as session:
        bound = await session.get(AgentThread, thread)
        actor, agent = bound.created_by, bound.agent_id
        start = await session.scalar(select(func.clock_timestamp()))
    with monkeypatch.context() as env:
        env.delenv("AGENTHUB_COACH_TOKEN")
        settings = Settings(testing=True)
        app = create_app(settings)
    app.state.db_session_factory = db_factory
    dispatched = []
    service = AgentRunService(
        db_factory,
        model_gateway_factory=lambda _: gateway,
        thread_context_provider=SqlAlchemyThreadContextProvider(db_factory),
        terminal_observer=lambda workspace, run: dispatched.append((workspace, run)),
        **run_policies(),
    )
    app.state.agent_run_service = service
    canary = "CoverageCanary" + uuid4().hex
    prefix = f"http://test/api/v1/workspaces/{ws}/"
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url=prefix,
            headers={"Authorization": "Bearer " + await session_token(db_factory, actor, settings)},
        ) as client:
            opened = await client.post(f"agents/{agent}/threads", json={"title": "offline"})
            assert opened.status_code == 201
            ordinary = opened.json()["id"]
            salt = "offline"
            while not (
                bucket := inclusion_bucket(salt=salt, workspace_id=str(ws), thread_id=ordinary)
            ):
                salt += "x"
            async with db_factory() as session:
                policies = OnlineEvaluationService(session)
                params = dict(workspace_id=ws, created_by=actor, salt=salt, status="PUBLISHED")
                hit = await policies.create_policy(**params, name="hit", sample_rate_bps=bucket + 1)
                miss = await policies.create_policy(**params, name="miss", sample_rate_bps=bucket)
                na = await policies.create_policy(
                    **params,
                    name="reference",
                    sample_rate_bps=10000,
                    scorers={"ids": ["answer_correctness"]},
                )
                await session.commit()

            async def report(policy):
                async with db_factory() as session:
                    result = await online_coverage(
                        session,
                        ws,
                        policy_id=policy.id if policy is not None else None,
                        start=start,
                        end=start + timedelta(days=1),
                    )
                for marker in (canary, str(ws), ordinary, str(thread), str(actor)):
                    assert marker not in str(result)
                return result

            body = dict(input_text=canary, client_token=uuid4().hex)
            coach_run, _ = await _submit(coach, path, body)
            submitted = await client.post(f"threads/{ordinary}/turns", json=body)
            assert submitted.status_code == 201
            run = UUID(submitted.json()["run_id"])
            assert dispatched == [(ws, run)]
            before = await report(hit)
            coach_only = await report(None)
            assert coach_only["ordinary"] is None and coach_only["coach"] == before["coach"]
            assert before["ordinary"]["eligible"] == before["ordinary"]["lost"] == 1
            assert before["coach"]["dispatched"] == before["coach"]["judgeable"] == 1
            async with db_factory() as session:
                # Simulate omitted transport, then deliver the same notification late.
                assert await terminal.reconcile(session, ws) is None
                await terminal.observe(session, ws, coach_run)
                await terminal.observe(session, *dispatched[0])
                samples = (
                    await session.scalars(select(Sample).where(Sample.workspace_id == ws))
                ).all()
                assert len(samples) == 2 and {s.source_run_id for s in samples} == {run}
                sample_id = next(s.id for s in samples if s.policy_id == hit.id)
                with pytest.raises(ValueError):
                    await online_coverage(
                        session,
                        uuid4(),
                        policy_id=hit.id,
                        start=start,
                        end=start + timedelta(days=1),
                    )
            unavailable = (await report(na))["ordinary"]
            assert unavailable["scored"] == 1 and unavailable["judgeable"] == 0
            excluded = (await report(miss))["ordinary"]
            assert excluded["eligible"] == 1 and excluded["sampled"] == excluded["lost"] == 0
            response = await client.post(
                f"evaluation/online-inbox/{sample_id}/feedback",
                json=dict(rating=-1, category="OTHER", comment=canary),
            )
            assert response.status_code == 200
            receipt = response.json()
            assert receipt["run_id"] == str(run)
            review = await client.post(
                f"feedback/{receipt['id']}/review",
                json=dict(expected_version=receipt["review_version"], decision="APPROVED"),
            )
            assert review.status_code == 200
            after = (await report(hit))["ordinary"]
            assert after["feedback"] == after["judgeable"] == after["dispatched"] == 1
            assert after["independent_review"] == after["lost"] == 0
            assert (await coach.delete(path)).status_code == 204
            final = await report(hit)
            assert (await report(None))["coach"] == final["coach"]
            assert final["ordinary"] == after
            assert final["coach"]["revoked"] == 1
            assert final["coach"]["eligible"] == final["coach"]["judgeable"] == 0
            assert len(gateway.requests) == 2
    finally:
        await service.stream_registry.aclose()
