"""PostgreSQL regression for feedback on a Run with a real ThreadTurn."""

from uuid import uuid4

import pytest
from sqlalchemy import func, select

from packages.core.errors.exceptions import AgentHubError
from packages.evaluation.online import OnlineEvaluationService, terminal
from packages.feedback.online_inbox import PERMISSIONS, list_inbox
from packages.feedback.service import FeedbackService
from packages.threads.models import AgentThread, ThreadTurn
from tests.integration.test_m7c_experiment_runner import (
    TEST_DATABASE_URL,
    db_factory,
    migrated_database,
)
from tests.integration.test_mi2_feedback_evidence import seed

__all__ = ["db_factory", "migrated_database"]
pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(not TEST_DATABASE_URL, reason="Isolated PostgreSQL required"),
]


@pytest.mark.asyncio
async def test_threaded_sample_feedback_replays_and_rejects_wrong_thread(db_factory):
    async with db_factory() as session:
        base, context, run, _, _ = await seed(session)
        context = context.model_copy(update={"permissions": frozenset(PERMISSIONS)})
        ws = run.workspace_id
        await OnlineEvaluationService(session).create_policy(
            workspace_id=ws,
            created_by=run.created_by,
            name="threaded",
            sample_rate_bps=10000,
            salt="fixture",
            status="PUBLISHED",
        )
        threads = [
            AgentThread(
                workspace_id=ws,
                agent_id=base["version"].agent_id,
                title=title,
                created_by=run.created_by,
            )
            for title in ("original", "unrelated")
        ]
        session.add_all(threads)
        await session.flush()
        turn = ThreadTurn(
            workspace_id=ws,
            thread_id=threads[0].id,
            sequence=1,
            user_input=run.input_text,
            agent_run_id=run.id,
            agent_version_id=run.agent_version_id,
            client_token=uuid4().hex,
            input_hash="0" * 64,
        )
        session.add(turn)
        await session.flush()
        run.thread_id, run.thread_turn_id = turn.thread_id, turn.id
        run.completed_at = await session.scalar(select(func.clock_timestamp()))
        await session.commit()
        await terminal.observe(session, ws, run.id)
        page = await list_inbox(session, context, ws, group="all", limit=10, offset=0)
        [item] = page["items"]
        service = FeedbackService()
        payload = {"rating": -1, "category": "FACTUAL", "corrected_answer": "Synthetic answer"}
        first = await service.from_sample(session, context, ws, item["sample_id"], **payload)
        assert (first.run_id, first.turn_id, first.status) == (run.id, turn.id, "PENDING")
        replay = await service.from_sample(session, context, ws, item["sample_id"], **payload)
        assert replay.id == first.id

        # Both IDs still match the forward pointer. Only the thread relation is broken.
        run.thread_id = threads[1].id
        await session.flush()
        with pytest.raises(AgentHubError) as mismatch:
            await service.submit(
                session,
                context,
                run_id=run.id,
                turn_id=turn.id,
                client_key="wrong-thread",
                **payload,
            )
        assert mismatch.value.code == "FEEDBACK_TURN_MISMATCH"
        await session.rollback()
