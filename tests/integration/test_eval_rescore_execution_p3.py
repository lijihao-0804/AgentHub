"""Phase 3: real RESCORE execution from persisted case results + evidence snapshot guard."""

from __future__ import annotations

from uuid import uuid4

import pytest
from sqlalchemy import select

from packages.core.canonical.json_hash import canonical_json_hash
from packages.core.config.settings import Settings
from packages.core.errors.exceptions import AgentHubError
from packages.evaluation.build_identity import StaticBuildIdentityProvider
from packages.evaluation.evidence.models import EvaluationEvidenceRecord
from packages.evaluation.history import ScoringRunService
from packages.evaluation.runner import ExperimentRunner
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
from tests.integration.test_m7ef_ablation_release_gate import _CountingDriver, _release_run

db_factory = _db_factory_fixture
migrated_database = _migrated_fixture

pytestmark = [
    pytest.mark.integration,
    pytest.mark.asyncio,
    pytest.mark.skipif(not TEST_DATABASE_URL, reason="isolated PostgreSQL required"),
]


async def _evidence_hash(session, workspace_id, run_id):
    rows = list(
        await session.scalars(
            select(EvaluationEvidenceRecord).where(
                EvaluationEvidenceRecord.workspace_id == workspace_id,
                EvaluationEvidenceRecord.experiment_run_id == run_id,
            )
        )
    )
    return canonical_json_hash(
        sorted(
            ({"id": str(r.id), "kind": r.kind, "payload_hash": r.payload_hash} for r in rows),
            key=lambda entry: entry["id"],
        )
    )


async def test_rescore_execution_completes_and_guards_evidence(db_factory) -> None:
    async with db_factory() as session:
        base = await _seed(session, label=f"p3-{uuid4().hex}")
        run, _baseline, _candidate, _context = await _release_run(session, base)
    await ExperimentRunner(
        db_factory,
        driver=_CountingDriver(),
        build_identity_provider=StaticBuildIdentityProvider("e" * 40),
    ).execute(run_id=run.id, owner="p3", settings=Settings(testing=True))
    async with db_factory() as session:
        ws = base["workspace_id"]
        digest = await _evidence_hash(session, ws, run.id)
        service = ScoringRunService(session)
        scoring = await service.create_rescore(
            workspace_id=ws,
            source_experiment_run_id=run.id,
            method_version="scoring-v1",
            created_by=base["user"].id,
            evidence_snapshot_hash=digest,
        )
        await session.commit()
        completed = await service.execute_rescore(workspace_id=ws, scoring_run_id=scoring.id)
        await session.commit()
        assert completed.state == "COMPLETED"
        assert completed.metrics_snapshot["case_count"] >= 1
        assert completed.metrics_snapshot["scoring_version"] == "legacy-v1"
        assert completed.metrics_snapshot["execution_coverage"] == 1.0
        # Repetitions are independent trials in the versioned scoring snapshot.
        assert completed.metrics_snapshot["failed_trial_count"] == 0
        assert completed.metrics_snapshot["failures_by_code"] == {}
        assert len(completed.metrics_snapshot["per_variant"]) == 2
        again = await service.execute_rescore(workspace_id=ws, scoring_run_id=scoring.id)
        assert again.state == "COMPLETED"

        stale = await service.create_rescore(
            workspace_id=ws,
            source_experiment_run_id=run.id,
            method_version="scoring-v2",
            created_by=base["user"].id,
            evidence_snapshot_hash="f" * 64,
        )
        await session.commit()
        with pytest.raises(AgentHubError) as exc:
            await service.execute_rescore(workspace_id=ws, scoring_run_id=stale.id)
        assert exc.value.code == "EVALUATION_RESCORE_EVIDENCE_CHANGED"
