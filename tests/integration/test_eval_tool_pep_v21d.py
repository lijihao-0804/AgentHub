"""V2-1d integration: ToolRuntime evaluation PEP — deny => zero handler dispatch."""

from __future__ import annotations

from uuid import uuid4

import pytest

from packages.evaluation.policy import (
    EvaluationExecutionPolicy,
    EvaluationExecutionPolicyVersion,
    create_or_get_binding,
    policy_version_hash,
)
from packages.evaluation.tool_adapter import ToolPolicy
from packages.tools.runtime import ToolRuntime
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


def _tool_spec(effect: str) -> dict:
    return {
        "kind": "builtin",
        "identity": "calculator",
        "input_schema": {"type": "object", "properties": {"expression": {"type": "string"}}},
        "effect": effect,
        "risk_level": "HIGH" if effect == "WRITE" else "LOW",
        "approval_policy": "ALWAYS" if effect == "WRITE" else "NEVER",
    }


async def _seed_case(session, effect: str):
    base = await _seed(session, label=f"v21d-{uuid4().hex}", tool_spec=_tool_spec(effect))
    ws, user = base["workspace_id"], base["user"].id
    policy = EvaluationExecutionPolicy(workspace_id=ws, name=f"pol-{uuid4().hex}", created_by=user)
    session.add(policy)
    await session.flush()
    payload = {"mode": "READ_ONLY", "tool_rules": {}, "limits": {}}
    version = EvaluationExecutionPolicyVersion(
        workspace_id=ws,
        policy_id=policy.id,
        revision=1,
        mode="READ_ONLY",
        policy_hash=policy_version_hash(payload),
        status="PUBLISHED",
        created_by=user,
    )
    session.add(version)
    await session.flush()
    run_id = uuid4()
    await create_or_get_binding(
        session,
        workspace_id=ws,
        experiment_run_id=uuid4(),
        agent_run_id=run_id,
        policy_version_id=version.id,
    )
    await session.commit()
    return base, version, run_id


def _instrument(runtime):
    calls = {"resolver": 0, "handler": 0}

    async def handler(*_args):
        calls["handler"] += 1
        return {"value": 4}

    def resolver(_definition):
        calls["resolver"] += 1
        return handler

    runtime._resolve_handler = resolver
    return calls


async def test_read_allowed_reaches_handler(db_factory) -> None:
    async with db_factory() as session:
        base, _version, run_id = await _seed_case(session, "READ")
    runtime = ToolRuntime(tool_policy=ToolPolicy(), session_factory=db_factory)
    calls = _instrument(runtime)
    ctx = base["context"].model_copy(update={"execution_origin": "EVALUATION"})
    result = await runtime.execute(
        context=ctx,
        agent_version_id=base["version"].id,
        tool_identity="calculator",
        arguments={"expression": "2 + 2"},
        tool_call_id="c1",
        evaluation_agent_run_id=run_id,
    )
    assert result.error_code is None
    assert calls == {"resolver": 1, "handler": 1}


async def test_write_denied_zero_dispatch(db_factory) -> None:
    async with db_factory() as session:
        base, version, run_id = await _seed_case(session, "WRITE")
    runtime = ToolRuntime(tool_policy=ToolPolicy(), session_factory=db_factory)
    calls = _instrument(runtime)
    ctx = base["context"].model_copy(update={"execution_origin": "EVALUATION"})
    result = await runtime.execute(
        context=ctx,
        agent_version_id=base["version"].id,
        tool_identity="calculator",
        arguments={"expression": "2 + 2"},
        tool_call_id="c2",
        evaluation_agent_run_id=run_id,
    )
    assert result.error_code == "EVALUATION_DISPATCH_DENIED"
    assert calls == {"resolver": 0, "handler": 0}


async def test_evaluation_origin_without_binding_is_denied(db_factory) -> None:
    async with db_factory() as session:
        base, _version, _run_id = await _seed_case(session, "READ")
    runtime = ToolRuntime(tool_policy=ToolPolicy(), session_factory=db_factory)
    calls = _instrument(runtime)
    ctx = base["context"].model_copy(update={"execution_origin": "EVALUATION"})
    result = await runtime.execute(
        context=ctx,
        agent_version_id=base["version"].id,
        tool_identity="calculator",
        arguments={"expression": "2 + 2"},
        tool_call_id="c3",
        evaluation_agent_run_id=None,
    )
    # Integration closure: EVALUATION context without a trusted binding FAILS CLOSED.
    assert result.error_code == "EVALUATION_BINDING_MISSING"
    assert calls == {"resolver": 0, "handler": 0}
