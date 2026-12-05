"""V2-1c integration: EvaluationDispatchGuard PDP decisions + append-only receipts."""

from __future__ import annotations

from uuid import uuid4

import pytest
from sqlalchemy import func, select

from packages.evaluation.policy import (
    EvaluationDispatchDecision,
    EvaluationDispatchGuard,
    EvaluationExecutionPolicy,
    EvaluationExecutionPolicyRevocation,
    EvaluationExecutionPolicyVersion,
    create_or_get_binding,
    policy_version_hash,
)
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


async def _setup(
    session,
    *,
    mode,
    tool_rules=None,
    scopes=None,
    environment_instance_id=None,
    limits=None,
):
    base = await _seed(session, label=f"v21c-{uuid4().hex}")
    ws, user = base["workspace_id"], base["user"].id
    policy = EvaluationExecutionPolicy(workspace_id=ws, name=f"pol-{uuid4().hex}", created_by=user)
    session.add(policy)
    await session.flush()
    payload = {
        "mode": mode,
        "tool_rules": tool_rules or {},
        "allowed_resource_scopes": scopes or [],
        "limits": limits or {},
    }
    version = EvaluationExecutionPolicyVersion(
        workspace_id=ws,
        policy_id=policy.id,
        revision=1,
        mode=mode,
        tool_rules=tool_rules or {},
        allowed_resource_scopes=scopes or [],
        limits=limits or {},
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
        environment_instance_id=environment_instance_id,
    )
    await session.commit()
    return ws, version, run_id


async def _decide(session, ws, run_id, **kwargs):
    guard = EvaluationDispatchGuard(session)
    return await guard.decide(workspace_id=ws, agent_run_id=run_id, **kwargs)


async def test_read_only_allow_and_deny_matrix(db_factory) -> None:
    async with db_factory() as session:
        ws, version, run_id = await _setup(
            session, mode="READ_ONLY", tool_rules={"calculator": "DENY"}
        )
        # T1: READ allowed (no rule).
        allow = await _decide(session, ws, run_id, effect="READ", tool_identity="search")
        assert allow.decision == "ALLOW" and allow.reason_code == "read_only_allow"
        # T1: WRITE denied.
        deny_write = await _decide(session, ws, run_id, effect="WRITE", tool_identity="search")
        assert deny_write.decision == "DENY" and deny_write.reason_code == "mode_read_only"
        # T7: unknown effect denied.
        deny_unknown = await _decide(session, ws, run_id, effect=None, tool_identity="search")
        assert deny_unknown.reason_code == "unknown_effect"
        # T16: external send (write-like) denied in READ_ONLY.
        deny_send = await _decide(session, ws, run_id, effect="EXTERNAL_SEND", tool_identity="http")
        assert deny_send.decision == "DENY"
        # tool rule denies an otherwise-read tool.
        deny_rule = await _decide(session, ws, run_id, effect="READ", tool_identity="calculator")
        assert deny_rule.reason_code == "tool_rule_denied"
        await session.commit()

        # append-only receipts: one row per decide, hashes 64 chars.
        rows = list(
            await session.scalars(
                select(EvaluationDispatchDecision).where(
                    EvaluationDispatchDecision.workspace_id == ws
                )
            )
        )
        assert len(rows) == 5
        assert all(len(r.decision_hash) == 64 for r in rows)

        # revocation blocks subsequent read dispatch.
        session.add(
            EvaluationExecutionPolicyRevocation(
                workspace_id=ws, policy_version_id=version.id, revoked_by=base_user(session)
            )
        )
        await session.commit()
        revoked = await _decide(session, ws, run_id, effect="READ", tool_identity="search")
        assert revoked.decision == "DENY" and revoked.reason_code == "policy_revoked"


async def test_sandbox_requires_allowed_destination(db_factory) -> None:
    async with db_factory() as session:
        ws, _version, run_id = await _setup(
            session, mode="SANDBOX", scopes=["res:1"], environment_instance_id=uuid4()
        )
        allowed = await _decide(
            session,
            ws,
            run_id,
            effect="WRITE",
            tool_identity="writer",
            resolved_destination={"scope": "res:1"},
        )
        assert allowed.decision == "ALLOW" and allowed.reason_code == "sandbox_scoped_allow"
        denied = await _decide(
            session,
            ws,
            run_id,
            effect="WRITE",
            tool_identity="writer",
            resolved_destination={"scope": "res:2"},
        )
        assert denied.decision == "DENY" and denied.reason_code == "destination_not_allowed"
        await session.commit()
        total = await session.scalar(
            select(func.count()).select_from(EvaluationDispatchDecision).where(
                EvaluationDispatchDecision.workspace_id == ws
            )
        )
        assert total == 2


async def test_sandbox_requires_environment_instance(db_factory) -> None:
    async with db_factory() as session:
        ws, _version, run_id = await _setup(session, mode="SANDBOX", scopes=["res:1"])
        decision = await _decide(
            session, ws, run_id, effect="WRITE", tool_identity="writer",
            resolved_destination={"scope": "res:1"},
        )
        assert decision.decision == "DENY"
        assert decision.reason_code == "sandbox_environment_missing"


async def test_sandbox_with_environment_allows_scoped_write(db_factory) -> None:
    async with db_factory() as session:
        ws, _version, run_id = await _setup(
            session, mode="SANDBOX", scopes=["res:1"], environment_instance_id=uuid4()
        )
        decision = await _decide(
            session, ws, run_id, effect="WRITE", tool_identity="writer",
            resolved_destination={"scope": "res:1"},
        )
        assert decision.decision == "ALLOW"
        assert decision.reason_code == "sandbox_scoped_allow"


def base_user(session):
    # revocation needs a user id; reuse the workspace seed's owner via a fresh query is
    # overkill here, so use a random UUID (FK is not enforced for revoked_by in this phase).
    return uuid4()
