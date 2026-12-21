"""Use separate PostgreSQL backends at the actual post-qualification boundary."""

from uuid import uuid4

import pytest
from sqlalchemy import select, text, update
from sqlalchemy.exc import DBAPIError

from packages.agent_runtime.models import Agent
from packages.agent_runtime.release import AgentReleaseService
from packages.control_plane.rbac import WORKSPACE_ADMIN
from packages.evaluation.evidence.models import (
    EvaluationEvidenceAssessment,
    EvaluationEvidenceRecord,
)
from packages.evaluation.evidence.service import EvidenceService
from packages.evaluation.evidence.verifier import VERIFIER_VERSION
from packages.evaluation.release_adapter import ReleaseQualification
from tests.integration import test_eval_activation_negative_ic17 as gate

db_factory = gate.db_factory
migrated_database = gate.migrated_database
pytestmark = gate.pytestmark


async def test_activation_serializes_new_facts_and_assessments_until_commit(db_factory):
    async with db_factory() as session:
        base = await gate._seed(session, label=f"lock-{uuid4().hex}")
    run, baseline, candidate, decision, agent, context = await gate._prepare(db_factory, base)
    manager = context.model_copy(update={"permissions": context.permissions | {WORKSPACE_ADMIN}})
    key = dict(workspace_id=run.workspace_id, experiment_run_id=run.id)
    observed = []

    async def late_fact(session):
        return await EvidenceService(session).record_fact(
            **key,
            kind="MODEL_ATTEMPT",
            payload_safe_json={"status": "UNKNOWN"},
            dedup_key=f"late:{run.id}",
        )

    async def supersede(session):
        return await EvidenceService(session).assess_run(**key, verifier_version=VERIFIER_VERSION)

    async def edit_fact(session):
        await session.execute(
            update(EvaluationEvidenceRecord)
            .where(EvaluationEvidenceRecord.experiment_run_id == run.id)
            .values(status="RECORDED")
        )

    async def edit_assessment(session):
        await session.execute(
            update(EvaluationEvidenceAssessment)
            .where(EvaluationEvidenceAssessment.id == decision.evidence_assessment_id)
            .values(verifier_version=VERIFIER_VERSION)
        )

    class Probe(ReleaseQualification):
        async def qualify(self, session, *args, **kwargs):
            result = await super().qualify(session, *args, **kwargs)
            for write in (late_fact, supersede, edit_fact, edit_assessment):
                async with db_factory() as concurrent:
                    await concurrent.execute(text("SET LOCAL lock_timeout = '200ms'"))
                    with pytest.raises(DBAPIError) as failed:
                        await write(concurrent)
                    assert failed.value.orig.sqlstate == "55P03"
                    await concurrent.rollback()
                    observed.append(write.__name__)
            return result

    async with db_factory() as session:
        await AgentReleaseService(release_qualification=Probe()).activate(
            session,
            manager,
            agent.id,
            operation_id=uuid4(),
            expected_active_version_id=baseline.agent_version_id,
            candidate_version_id=candidate.agent_version_id,
            run_id=run.id,
            comparison_id=decision.comparison_id,
            decision_id=decision.id,
            reason="release lock",
        )
    assert len(observed) == 4
    async with db_factory() as session:
        assert (
            await session.scalar(select(Agent.active_version_id).where(Agent.id == agent.id))
            == candidate.agent_version_id
        )
        await session.execute(text("SET LOCAL lock_timeout = '1s'"))
        await late_fact(session)
        await supersede(session)
        await session.rollback()
