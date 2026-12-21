"""M1: parent finalization can bypass observation after a child has dispatched."""

from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select

from apps.run_policies import run_policies
from packages.agent_runtime.models import AgentRunEvent, RunStep
from packages.agent_runtime.research_runtime import execute_research_subagents
from packages.agent_runtime.runtime_service import AgentRunService
from packages.model_gateway.errors import ModelGatewayError, ModelGatewayErrorCode
from packages.tools.contracts import ToolResult
from tests.integration.test_hidden_runtime_recovery import seed_run
from tests.integration.test_m5a_approval_runtime import TEST_DATABASE_URL
from tests.integration.test_m5a_approval_runtime import db_factory as db_factory
from tests.integration.test_m5a_approval_runtime import migrated_database as migrated_database
from tests.integration.test_review_shared_read_recovery_pg import _reload, _worker
from tests.support.ae6b_database_urls import require_isolated_test_database_url
from tests.unit.test_research_p1rt import READ
from tests.unit.test_research_runtime import ARGS, RESPONSE

pytestmark = [
    pytest.mark.integration,
    pytest.mark.asyncio,
    pytest.mark.skipif(not TEST_DATABASE_URL, reason="isolated PostgreSQL required"),
]
if TEST_DATABASE_URL:
    require_isolated_test_database_url(TEST_DATABASE_URL)


@pytest.mark.parametrize(
    "scenario,parent_status,expected",
    [
        ("lost_reply", "SUCCEEDED", "NEEDS_ATTENTION"),
        ("lost_reply", "FAILED", "NEEDS_ATTENTION"),
        ("unknown_read", "SUCCEEDED", "NEEDS_ATTENTION"),
        ("refused", "FAILED", "FAILED"),
        ("refused", "SUCCEEDED", "SUCCEEDED"),
        ("success", "SUCCEEDED", "SUCCEEDED"),
    ],
)
async def test_parent_finish_without_observation(db_factory, scenario, parent_status, expected):
    base, run = await seed_run(db_factory)
    graph, state, send = _worker(db_factory, run)
    if scenario == "lost_reply":
        # The non-checkpoint gateway may retry. Its later success cannot settle
        # the first send. Neither a ledger nor a child checkpoint can help here.
        graph._checkpoint_active = False
        send.side_effect = [TimeoutError(), RESPONSE]
    elif scenario == "unknown_read":
        send.return_value = READ
        graph._execute_published_read = AsyncMock(
            return_value=ToolResult.failure("UNKNOWN_OUTCOME", "reply lost")
        )
    elif scenario == "refused":
        send.side_effect = ModelGatewayError(ModelGatewayErrorCode.MODEL_AUTH_FAILED)

    await execute_research_subagents(graph, state, ARGS)
    records = state["usage_records"]
    checkpoint = (await _reload(db_factory, run.id)).subtask_checkpoints
    if scenario == "lost_reply":
        assert checkpoint is None
        assert [r["attempt_status"] for r in records] == ["FAILED", "SUCCEEDED"]
        assert records[0]["dispatch_uncertain"] is True
    else:
        (child,) = checkpoint["results"].values()
        assert child["trace"]["unknown"] is (scenario == "unknown_read")
        (record,) = records
        assert record["attempt_status"] == ("FAILED" if scenario == "refused" else "SUCCEEDED")
        assert not record.get("dispatch_uncertain")
        if scenario == "unknown_read":
            # The checkpoint committed before the read node returned its patch.
            graph._execute_published_read.assert_awaited_once()
            records = []

    failure = "AGENT_MAX_STEPS_EXCEEDED" if parent_status == "FAILED" else None
    output = "parent answer" if parent_status == "SUCCEEDED" else None
    result = await AgentRunService(db_factory, **run_policies())._complete_run(
        base["context"],
        run.id,
        status=parent_status,
        final_output=output,
        failure_code=failure,
        model_step_count=1,
        tool_call_count=1,
        usage_records=records,
        pending_finish={"status": parent_status, "safe_metadata": {"error_code": failure}},
    )
    stored = await _reload(db_factory, run.id)
    code = "UNKNOWN_OUTCOME" if expected == "NEEDS_ATTENTION" else failure
    assert result.status == stored.status == expected
    assert result.failure_code == stored.failure_code == code
    assert (
        result.final_output == stored.final_output == (output if expected == "SUCCEEDED" else None)
    )
    assert stored.subtask_checkpoints == (checkpoint if scenario == "unknown_read" else None)
    async with db_factory() as session:
        finish = (
            await session.scalars(
                select(RunStep).where(RunStep.agent_run_id == run.id, RunStep.kind == "FINISH")
            )
        ).one()
        event = (
            await session.scalars(select(AgentRunEvent).where(AgentRunEvent.agent_run_id == run.id))
        ).one()
        assert (
            finish.status == finish.safe_metadata["status"] == event.payload["status"] == expected
        )
        assert finish.safe_metadata.get("error_code") == event.payload.get("failure_code") == code
        assert event.event_type == ("run.completed" if expected == "SUCCEEDED" else "run.failed")
        assert event.payload.get("output") == stored.final_output
