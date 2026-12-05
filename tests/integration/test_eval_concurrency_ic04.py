"""IC-04: concurrency, permit replay, revocation race (real PostgreSQL)."""

from __future__ import annotations

import asyncio
from uuid import UUID

import pytest

from packages.core.errors.exceptions import AgentHubError
from packages.evaluation.policy import consume_dispatch_permit
from packages.evaluation.policy.models import EvaluationExecutionPolicyRevocation
from tests.integration.test_eval_dispatch_guard_v21c import _decide, _setup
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


async def _consume(factory, permit_id: UUID) -> str:
    async with factory() as session:
        try:
            await consume_dispatch_permit(session, permit_id=permit_id)
            await session.commit()
            return "ok"
        except AgentHubError as exc:
            await session.rollback()
            return exc.code


async def test_permit_double_consume_exactly_once(db_factory) -> None:
    async with db_factory() as session:
        ws, _version, run_id = await _setup(session, mode="READ_ONLY")
        decision = await _decide(session, ws, run_id, effect="READ", tool_identity="search")
        assert decision.decision == "ALLOW" and decision.permit_id
        await session.commit()
        permit_id = UUID(decision.permit_id)
    results = await asyncio.gather(_consume(db_factory, permit_id), _consume(db_factory, permit_id))
    assert results.count("ok") == 1
    assert results.count("EVALUATION_DISPATCH_PERMIT_REPLAY") == 1


async def test_revocation_between_decide_and_consume_blocks_permit(db_factory) -> None:
    async with db_factory() as session:
        ws, version, run_id = await _setup(session, mode="READ_ONLY")
        decision = await _decide(session, ws, run_id, effect="READ", tool_identity="search")
        assert decision.decision == "ALLOW"
        session.add(
            EvaluationExecutionPolicyRevocation(
                workspace_id=ws,
                policy_version_id=version.id,
                revoked_by=version.created_by,
                reason="revoked mid-flight",
            )
        )
        await session.commit()
        permit_id = UUID(decision.permit_id)
    assert await _consume(db_factory, permit_id) == "EVALUATION_POLICY_REVOKED"


async def test_max_dispatch_concurrency_respects_limit(db_factory) -> None:
    async with db_factory() as session:
        ws, _version, run_id = await _setup(session, mode="READ_ONLY", limits={"max_dispatch": 1})
        await session.commit()

    async def attempt() -> tuple[str, str]:
        async with db_factory() as session:
            try:
                decision = await _decide(
                    session, ws, run_id, effect="READ", tool_identity="search"
                )
                await session.commit()
                return decision.decision, decision.reason_code
            except AgentHubError as exc:
                await session.rollback()
                return "ERROR", exc.code

    results = await asyncio.gather(attempt(), attempt())
    decisions = sorted(r[0] for r in results)
    assert decisions == ["ALLOW", "DENY"], results
    deny_reason = next(r[1] for r in results if r[0] == "DENY")
    assert deny_reason == "budget_exhausted"
