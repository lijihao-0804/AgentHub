"""Existing risk signals are distinct from permission to score or write feedback."""

from datetime import UTC, datetime
from uuid import uuid4

import pytest
from sqlalchemy import select

from packages.agent_runtime.models import AgentRun
from packages.evaluation.online import terminal
from packages.feedback.models import RunFeedback
from packages.threads.coach_models import CoachBinding
from tests.unit.test_eval_v3_inbox import BODY
from tests.unit.test_eval_v3_inbox import case as case


@pytest.mark.asyncio
async def test_pending_settlement_preserves_only_authorized_historical_signal(case):
    run = case.sql.get(AgentRun, case.run)
    run.status = "NEEDS_ATTENTION"
    case.sql.commit()
    await terminal.observe(case.db, case.ws, case.run)
    case.db.scalars.assert_not_awaited()
    case.db.scalar.assert_not_awaited()
    case.db.commit.assert_not_awaited()
    async with case.client as api:
        response = await api.get(case.path)
        assert response.json()["items"][0]["signals"] == ["NEEDS_ATTENTION"]
        assert "private" not in response.text
        assert (await api.post(case.post, json=BODY)).status_code == 404
        assert case.sql.scalar(select(RunFeedback.id)) is None
        case.sql.add(
            CoachBinding(
                workspace_id=case.ws,
                thread_id=case.thread,
                conversation_id=uuid4(),
                revoked_at=datetime.now(UTC),
            )
        )
        case.sql.commit()
        assert (await api.get(case.path, params={"group": "all"})).json()["items"] == []
