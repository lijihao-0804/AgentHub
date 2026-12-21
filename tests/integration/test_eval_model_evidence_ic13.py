"""IC-13: runtime model steps auto-record MODEL_ATTEMPT evidence for bound eval runs."""

from __future__ import annotations

from uuid import uuid4

import pytest
from sqlalchemy import select

from apps.run_policies import run_policies
from packages.agent_runtime.runtime import AgentRunService
from packages.core.config.settings import Settings
from packages.evaluation.build_identity import StaticBuildIdentityProvider
from packages.evaluation.evidence.models import EvaluationEvidenceRecord
from packages.evaluation.runner import AgentRuntimeEvaluationDriver, ExperimentRunner
from packages.model_gateway.contracts import ModelResponse, ModelUsage
from tests.integration.test_m4c_agent_runtime import ScriptedGateway, _seed
from tests.integration.test_m5a_approval_runtime import (  # noqa: F401
    TEST_DATABASE_URL,
)
from tests.integration.test_m5a_approval_runtime import (
    db_factory as _db_factory_fixture,
)
from tests.integration.test_m5a_approval_runtime import (
    migrated_database as _migrated_fixture,
)
from tests.integration.test_m7b_experiments import _manager_context
from tests.integration.test_m7ef_ablation_release_gate import _release_run

db_factory = _db_factory_fixture
migrated_database = _migrated_fixture

pytestmark = [
    pytest.mark.integration,
    pytest.mark.asyncio,
    pytest.mark.skipif(not TEST_DATABASE_URL, reason="isolated PostgreSQL required"),
]

_RESPONSE = ModelResponse(
    content="fixture answer",
    provider="fake",
    model="frozen-model-a",
    usage=ModelUsage(input_tokens=10, output_tokens=5, total_tokens=15, cached_tokens=0),
)


async def test_model_step_records_model_attempt_evidence(db_factory) -> None:
    async with db_factory() as session:
        base = await _seed(session, label=f"ic13m-{uuid4().hex}")
        run, _baseline, _candidate, _context = await _release_run(
            session, base, category="KNOWLEDGE_QA"
        )

    async def context_factory(_run):
        return _manager_context(base).model_copy(update={"execution_origin": "EVALUATION"})

    driver = AgentRuntimeEvaluationDriver(
        AgentRunService(
            db_factory,
            model_gateway_factory=lambda _session: ScriptedGateway(
                [_RESPONSE, _RESPONSE, _RESPONSE, _RESPONSE]
            ),
            **run_policies(),
        ),
        context_factory,
    )
    await ExperimentRunner(
        db_factory, driver=driver, build_identity_provider=StaticBuildIdentityProvider("e" * 40)
    ).execute(run_id=run.id, owner="ic13m", settings=Settings(testing=True))
    async with db_factory() as session:
        records = list(
            await session.scalars(
                select(EvaluationEvidenceRecord).where(
                    EvaluationEvidenceRecord.workspace_id == base["workspace_id"],
                    EvaluationEvidenceRecord.experiment_run_id == run.id,
                    EvaluationEvidenceRecord.kind == "MODEL_ATTEMPT",
                )
            )
        )
    assert records, "runtime model steps must record MODEL_ATTEMPT evidence for bound eval runs"
    assert records[0].payload_safe_json["actor_role"] == "AGENT"
