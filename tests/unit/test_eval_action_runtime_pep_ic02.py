"""IC-02 unit: ActionRuntime enforces evaluation PEP (fail-closed) for WRITE actions."""

from __future__ import annotations

from types import SimpleNamespace
from uuid import uuid4

import pytest

from packages.evaluation.tool_adapter import ToolPolicy
from packages.tools.actions import ActionExecutionResult, ActionRuntime
from packages.tools.contracts import ToolSourceKind


class _Effect:
    value = "WRITE"


class _Executor:
    def __init__(self) -> None:
        self.calls = 0

    async def execute(self, context, definition, arguments, *, idempotency_key):
        self.calls += 1
        return ActionExecutionResult.succeeded({"ok": True})


class _Registry:
    def __init__(self, executor: _Executor) -> None:
        self._executor = executor

    def resolve_for(self, definition):
        return self._executor


def _definition():
    return SimpleNamespace(
        effect=_Effect(),
        source_kind=ToolSourceKind.BUILTIN,
        identity="create_ticket",
        revision_id=None,
        timeout_seconds=5,
    )


@pytest.mark.asyncio
async def test_evaluation_action_without_binding_is_denied() -> None:
    executor = _Executor()
    runtime = ActionRuntime(
        tool_policy=ToolPolicy(),
        session_factory=None,
        registry=_Registry(executor),
    )
    context = SimpleNamespace(workspace_id=str(uuid4()), execution_origin="EVALUATION")
    result = await runtime.execute(
        context, _definition(), {"a": 1}, idempotency_key="k", evaluation_agent_run_id=None
    )
    assert result.status.value == "FAILED"
    assert result.failure_code == "EVALUATION_BINDING_MISSING"
    assert executor.calls == 0


@pytest.mark.asyncio
async def test_non_evaluation_action_still_executes() -> None:
    executor = _Executor()
    runtime = ActionRuntime(session_factory=None, registry=_Registry(executor))
    context = SimpleNamespace(workspace_id=str(uuid4()), execution_origin="API")
    result = await runtime.execute(
        context, _definition(), {"a": 1}, idempotency_key="k"
    )
    assert result.status.value == "SUCCEEDED"
    assert executor.calls == 1
