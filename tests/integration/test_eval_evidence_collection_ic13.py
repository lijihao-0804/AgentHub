"""IC-13: tool/action dispatch auto-records EvidenceRecord for bound evaluation runs."""

from __future__ import annotations

import pytest
from sqlalchemy import select

from packages.evaluation.evidence.models import EvaluationEvidenceRecord
from packages.evaluation.policy import load_binding
from packages.evaluation.tool_adapter import ToolPolicy
from packages.tools.runtime import ToolRuntime
from tests.integration.test_eval_tool_pep_v21d import _instrument, _seed_case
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


async def test_bound_tool_dispatch_records_evidence(db_factory) -> None:
    async with db_factory() as session:
        base, _version, run_id = await _seed_case(session, "READ")
        binding = await load_binding(
            session, workspace_id=base["workspace_id"], agent_run_id=run_id
        )
        assert binding is not None
        experiment_run_id = binding.experiment_run_id
    runtime = ToolRuntime(tool_policy=ToolPolicy(), session_factory=db_factory)
    _instrument(runtime)
    ctx = base["context"].model_copy(update={"execution_origin": "EVALUATION"})
    result = await runtime.execute(
        context=ctx,
        agent_version_id=base["version"].id,
        tool_identity="calculator",
        arguments={"expression": "2 + 2"},
        tool_call_id="ic13",
        evaluation_agent_run_id=run_id,
    )
    assert result.error_code is None
    second = await runtime.execute(
        context=ctx,
        agent_version_id=base["version"].id,
        tool_identity="calculator",
        arguments={"expression": "2 + 2"},
        tool_call_id="ic13-repeat",
        evaluation_agent_run_id=run_id,
    )
    assert second.error_code is None
    async with db_factory() as session:
        records = list(
            await session.scalars(
                select(EvaluationEvidenceRecord).where(
                    EvaluationEvidenceRecord.workspace_id == base["workspace_id"],
                    EvaluationEvidenceRecord.experiment_run_id == experiment_run_id,
                    EvaluationEvidenceRecord.kind == "TOOL_DISPATCH",
                )
            )
        )
    assert len(records) == 2
    assert {r.payload_safe_json["execution_id"] for r in records} == {"ic13", "ic13-repeat"}
    assert records[0].payload_safe_json["actor_role"] == "AGENT"
    assert records[0].payload_safe_json["execution_origin"] == "EVALUATION_SANDBOX"
