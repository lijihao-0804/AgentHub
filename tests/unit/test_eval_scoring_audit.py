import json
from types import SimpleNamespace as NS
from unittest.mock import Mock
from uuid import uuid4

import pytest

from packages.core.canonical.json_hash import canonical_json_hash
from packages.evaluation.judge import (
    STRICT_ANSWER_QUALITY_RUBRIC,
    AnswerQualityJudge,
    FrozenJudgeProfile,
    detect_same_family_judge,
)
from packages.evaluation.scoring import dispatch
from tests.unit.test_eval_p1c1 import fixture
from tests.unit.test_eval_regate_trial_snapshot_v3 import _calculate, _fixture


@pytest.mark.parametrize("fault", ["missing", "partial", "string", "duplicate"])
def test_strict_judge_requires_explicit_boolean_vetoes(fault):
    rubric = STRICT_ANSWER_QUALITY_RUBRIC
    profile = FrozenJudgeProfile("fake", "model", 0, 512, 10, "id", "ref", rubric)
    judge = AnswerQualityJudge(profile, Mock())
    veto = {check.name: False for check in rubric.veto_checks}
    payload = {"scores": {d.name: 4 for d in rubric.dimensions}, "veto": veto}
    assert judge.verdict_from_raw(json.dumps(payload))["score"] == 1
    if fault == "missing":
        del payload["veto"]
    elif fault == "partial":
        veto.popitem()
    elif fault == "string":
        veto["hallucinated_fact"] = "true"
    raw = json.dumps(payload)
    if fault == "duplicate":
        raw = raw.replace('"veto":', '"veto":{"hallucinated_fact":true},"veto":')
    assert judge.verdict_from_raw(raw)["status"] == "UNPARSEABLE"


def test_bare_reasoning_model_family():
    assert detect_same_family_judge("openai/o3", ["gpt-4o"])["same_family_warning"]


@pytest.mark.parametrize("fault", ["quality", "case", "execution", "source_status"])
def test_regate_rejects_invalid_or_substituted_trial(fault):
    a, b, plan, snapshot = _fixture()
    trial = snapshot["trial_snapshot"]["trials"][0]
    if fault == "quality":
        trial["quality_score"] = 2
    elif fault == "case":
        trial["case_key"] = "another"
    elif fault == "execution":
        trial["execution_status"] = "RUNNING"
    else:
        plan[0]["execution_status"] = "FAILED"
    report = _calculate(a, b, plan, snapshot)
    assert report["paired"]["invalid_reason"] in {"malformed_trial", "case_result_mismatch"}
    assert all(metric["status"] == "UNAVAILABLE" for metric in report["metrics"].values())


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", ["payload", "manifest", "running"])
async def test_worker_rechecks_evidence_body_and_frozen_manifest(fault):
    row, session = fixture()
    row.metrics_snapshot = {"dispatch_phase": "QUEUED"}
    evidence = NS(
        id=uuid4(), kind="MODEL", payload_safe_json={}, payload_hash=canonical_json_hash({})
    )
    row.evidence_snapshot_hash = canonical_json_hash(
        [{"id": str(evidence.id), "kind": evidence.kind, "payload_hash": evidence.payload_hash}]
    )
    spec = {"evaluator_manifest": {}}
    experiment = NS(spec_json=spec, spec_hash=canonical_json_hash(spec), evaluator_manifest={})
    source = NS(
        id=uuid4(),
        experiment_id=uuid4(),
        profile_version_id=None,
        experiment_spec_hash=experiment.spec_hash,
        status="RUNNING" if fault == "running" else "SUCCEEDED",
    )
    if fault == "payload":
        evidence.payload_safe_json = {"changed": True}
    elif fault == "manifest":
        experiment.evaluator_manifest = {"changed": True}
    session.scalar.side_effect = [row, row, row, source, experiment]
    session.scalars.return_value = [evidence]
    await dispatch.execute(session, row.workspace_id, row.id)
    assert row.state == "FAILED"
    assert (
        row.metrics_snapshot["error_code"]
        == {
            "payload": "EVALUATION_RESCORE_EVIDENCE_CHANGED",
            "manifest": "EVALUATION_EXPERIMENT_INTEGRITY_ERROR",
            "running": "EVALUATION_SOURCE_RUN_NOT_TERMINAL",
        }[fault]
    )
    session.execute.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("config", [{"ids": ["latncy"]}, {"latncy": True}, {"ids": "latency"}])
async def test_online_publish_rejects_unusable_policy(config):
    from packages.core.errors.exceptions import AgentHubError
    from packages.evaluation.online.service import OnlineEvaluationService

    row, session = fixture()
    service = OnlineEvaluationService(session)
    policy = NS(status="DRAFT", scorers=config)
    session.scalar.return_value = policy
    with pytest.raises(AgentHubError, match="scorer"):
        await service.publish_policy(workspace_id=row.workspace_id, policy_id=row.id)
    assert policy.status == "DRAFT"
    with pytest.raises(AgentHubError, match="scorer"):
        await service.create_policy(
            workspace_id=row.workspace_id,
            created_by=uuid4(),
            name="synthetic",
            sample_rate_bps=10000,
            salt="s",
            scorers=config,
            status="PUBLISHED",
        )
    session.add.assert_not_called()


@pytest.mark.asyncio
async def test_statistics_rejects_replaced_manifest_before_evaluation(monkeypatch):
    from unittest.mock import AsyncMock

    from packages.control_plane.rbac import EVALUATION_READ
    from packages.core.errors.exceptions import AgentHubError
    from packages.evaluation.metrics_service import EvaluationMetricsService
    from packages.evaluation.statistics_service import EvaluationStatisticsService

    spec = {"evaluator_manifest": {"judge_profile": {"model": "frozen"}}}
    digest = canonical_json_hash(spec)
    run = NS(experiment_id=uuid4(), experiment_spec_hash=digest)
    session = AsyncMock()
    session.scalar.return_value = NS(spec_json=spec, spec_hash=digest, evaluator_manifest={})
    monkeypatch.setattr(EvaluationMetricsService, "_load_run", AsyncMock(return_value=run))
    context = NS(permissions={EVALUATION_READ}, workspace_id=str(uuid4()))
    with pytest.raises(AgentHubError) as exc:
        await EvaluationStatisticsService().compute(session, context=context, run_id=uuid4())
    assert exc.value.code == "EVALUATION_EXPERIMENT_INTEGRITY_ERROR"
    session.scalars.assert_not_called()
