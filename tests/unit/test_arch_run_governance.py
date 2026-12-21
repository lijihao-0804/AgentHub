"""Origin failures must never turn an isolated run into ordinary dispatch."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest

from packages.agent_runtime.runtime_service import AgentRunService
from packages.core.errors.exceptions import AgentHubError
from packages.evaluation import run_adapter

pytestmark = pytest.mark.asyncio


@pytest.mark.parametrize("origin", [None, "untrusted"])
async def test_unconfigured_or_invalid_origin_cannot_apply_online_effects(origin):
    service = AgentRunService(
        Mock(),
        summary_request_counter=None,
        run_governance=(
            None
            if origin is None
            else SimpleNamespace(restore_origin=AsyncMock(return_value=origin))
        ),
    )
    run = SimpleNamespace(id=uuid4(), workspace_id=uuid4(), created_by=uuid4(), thread_id=uuid4())
    ctx = SimpleNamespace(execution_origin="API")
    with pytest.raises(AgentHubError) as error:
        await service._restore_origin(AsyncMock(), ctx, run)
    assert error.value.code == (
        "EVALUATION_BINDING_UNAVAILABLE" if origin is None else "EVALUATION_BINDING_CORRUPT"
    )
    assert not await service._allow_online_effects(AsyncMock(), ctx, run)


@pytest.mark.parametrize("mode", ["legacy", "missing", "frozen"])
async def test_missing_binding_after_dispatch_only_allowed_for_linked_legacy(monkeypatch, mode):
    session = AsyncMock()
    session.add = Mock()
    session.__aenter__.return_value = session
    service = AgentRunService(
        lambda: session, run_governance=run_adapter.RunGovernance(), summary_request_counter=None
    )
    monkeypatch.setattr(run_adapter, "load_binding", AsyncMock(return_value=None))
    link = (
        None
        if mode == "missing"
        else SimpleNamespace(policy_version_id=None if mode == "legacy" else uuid4())
    )
    monkeypatch.setattr(run_adapter, "linked_experiment", AsyncMock(return_value=link))
    ctx = SimpleNamespace(
        execution_origin="EVALUATION", workspace_id=str(uuid4()), user_id=str(uuid4())
    )
    step = service._append_step(ctx, uuid4(), 3, kind="MODEL", status="SUCCEEDED")
    if mode == "legacy":
        await step
        session.commit.assert_awaited_once()
    else:
        with pytest.raises(AgentHubError) as error:
            await step
        assert error.value.code == "EVALUATION_BINDING_MISSING"
        session.commit.assert_not_awaited()
