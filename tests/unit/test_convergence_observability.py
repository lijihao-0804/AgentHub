from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest

from apps.api.routes.agent_runs import _run_response
from apps.api.schemas.agent_runs import AgentRunResponse
from packages.control_plane.rbac import DEVELOPER_PERMISSIONS, VIEWER_PERMISSIONS
from packages.core.errors.exceptions import AgentHubError
from packages.observability.evidence import RunEvidenceService
from packages.observability.runs import RunQueryService

BODY = "synthetic-private-run-body"


@pytest.fixture
def run():
    now = datetime.now(UTC)
    return AgentRunResponse(
        id=uuid4(),
        workspace_id=uuid4(),
        agent_version_id=uuid4(),
        created_by=uuid4(),
        created_at=now,
        started_at=now,
        completed_at=now,
        status="SUCCEEDED",
        input_text=BODY,
        final_output=BODY,
        failure_code=None,
        resolved_spec_hash=None,
        model_step_count=1,
        tool_call_count=0,
        total_input_tokens=3,
        total_output_tokens=2,
        total_tokens=5,
        total_cached_tokens=0,
        total_cost_amount=None,
        cost_currency=None,
        cost_is_estimate=None,
        effective_knowledge_snapshots=[
            {
                "snapshot_id": str(uuid4()),
                "snapshot_hash": "a" * 64,
                "raw_content": BODY,
                "knowledge_base_id": {"text": BODY},
                "binding_mode": BODY,
            }
        ],
    )


def test_downgrade_filters_snapshot_without_mutating_original(run):
    context = SimpleNamespace(permissions=VIEWER_PERMISSIONS)
    result = _run_response(context, run)
    assert BODY not in result.model_dump_json()
    assert result.total_tokens == 5
    assert result.effective_knowledge_snapshots == [
        {
            "snapshot_id": run.effective_knowledge_snapshots[0]["snapshot_id"],
            "snapshot_hash": "a" * 64,
        }
    ]
    context.permissions = DEVELOPER_PERMISSIONS
    allowed = _run_response(context, run)
    assert allowed.input_text == allowed.final_output == BODY
    assert allowed.effective_knowledge_snapshots[0]["raw_content"] == BODY


@pytest.mark.asyncio
async def test_detail_does_not_trust_values_inside_snapshot_keys(run):
    context = SimpleNamespace(permissions=VIEWER_PERMISSIONS, workspace_id=str(run.workspace_id))
    row = MagicMock()
    row.__getitem__.side_effect = [SimpleNamespace(**run.model_dump(), thread_id=None), 1]
    session = MagicMock()
    session.execute = AsyncMock()
    session.execute.return_value = MagicMock()
    session.execute.return_value.first.return_value = row
    factory = MagicMock()
    factory.return_value.__aenter__.return_value = session
    detail = await RunQueryService(factory).get_detail(context, run.id)
    assert BODY not in str(detail)
    assert (
        detail["effective_knowledge_snapshots"]
        == _run_response(context, run).effective_knowledge_snapshots
    )


@pytest.mark.asyncio
async def test_viewer_cannot_read_recorded_chunk(run):
    context = SimpleNamespace(permissions=VIEWER_PERMISSIONS, workspace_id=str(run.workspace_id))
    session = AsyncMock()
    session.scalar.return_value = run
    with pytest.raises(AgentHubError) as denied:
        await RunEvidenceService().content(
            session, context, run.id, snapshot_id=uuid4(), chunk_id="synthetic"
        )
    assert denied.value.status_code == 403
    session.scalars.assert_not_awaited()
