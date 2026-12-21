"""Offline regressions for release qualification and summary reservation."""

from contextlib import nullcontext
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest

from packages.agent_runtime.summary_service import (
    SummaryJobKey,
    SummaryJobService,
    SummaryServiceError,
)
from packages.core.errors.exceptions import AgentHubError
from packages.evaluation import release_adapter as release
from packages.evaluation.policy.policy import policy_version_hash
from packages.evaluation.pricing_adapter import SnapshotPricing
from packages.evaluation.reproducibility import pricing_snapshot_content_hash
from tests.unit.test_summary_snapshot_pricing import _row


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "fault", [None, "policy", "hash", "profile", "environment", "budget", "env_content"]
)
async def test_qualification_rechecks_frozen_runtime(monkeypatch, fault):
    policy = release.EvaluationExecutionPolicyVersion(
        id=uuid4(),
        mode="READ_ONLY",
        status="PUBLISHED",
        policy_hash=policy_version_hash({"mode": "READ_ONLY"}),
    )
    run = SimpleNamespace(
        id=uuid4(),
        workspace_id=uuid4(),
        experiment_id=uuid4(),
        status="SUCCEEDED",
        split="HOLDOUT",
        purpose="RELEASE_GATE",
        execution_policy_version_id=policy.id,
        profile_version_id=None,
        environment_profile_version_id=None,
        budget_policy={},
    )
    runtime = {
        "execution_policy": {
            "version_id": str(uuid4() if fault == "policy" else policy.id),
            "policy_hash": "0" * 64 if fault == "hash" else policy.policy_hash,
            "mode": policy.mode,
        }
    }
    if fault in ("profile", "environment"):
        runtime[fault] = {"version_id": str(uuid4())}
    if fault == "budget":
        run.budget_policy = {"max_tokens": 999}
    experiment = SimpleNamespace(spec_json={"runtime": runtime})
    experiments = release.ExperimentService
    monkeypatch.setattr(experiments, "get_run", AsyncMock(return_value=(run, 1)))
    monkeypatch.setattr(experiments, "get_experiment", AsyncMock(return_value=experiment))
    monkeypatch.setattr(release.EvaluationMetricsService, "get_comparison", AsyncMock())
    decision = SimpleNamespace(
        id=uuid4(),
        workspace_id=run.workspace_id,
        policy_id=uuid4(),
        comparison_id=uuid4(),
        status="PASS",
        method_version=release.RELEASE_GATE_METHOD_VERSION,
        evidence_assessment_id=uuid4(),
        evidence_assessment_hash="a" * 64,
        scoring_run_id=None,
    )
    monkeypatch.setattr(
        release.EvaluationReleaseGateService, "get_decision", AsyncMock(return_value=decision)
    )
    monkeypatch.setattr(release.EvaluationReleaseGateService, "get_policy", AsyncMock())
    monkeypatch.setattr(
        release.EvidenceService, "require_release_evidence", AsyncMock(return_value="b" * 64)
    )
    variants = [
        SimpleNamespace(
            agent_version_id=uuid4(),
            resolved_spec_hash=digit * 64,
            effective_knowledge_snapshots=[],
        )
        for digit in "12"
    ]
    monkeypatch.setattr(experiments, "verify_release_variants", AsyncMock(return_value=variants))
    session = AsyncMock()
    session.scalar.side_effect = [policy]
    if fault == "env_content":
        env = SimpleNamespace(
            id=uuid4(),
            status="PUBLISHED",
            kind="sandbox",
            version="1",
            capability_manifest={},
            resource_scope={},
        )
        run.environment_profile_version_id = env.id
        runtime["environment"] = {"version_id": str(env.id), "snapshot_hash": "0" * 64}
        session.scalar.side_effect = [policy, env]
    qualification = release.ReleaseQualification().qualify(
        session,
        SimpleNamespace(workspace_id=str(run.workspace_id)),
        policy_id=decision.policy_id,
        run_id=run.id,
        comparison_id=decision.comparison_id,
        decision_id=decision.id,
    )
    if fault is None:
        result = await qualification
        assert result.binding_hash == result.evidence.binding_hash()
    else:
        with pytest.raises(AgentHubError) as error:
            await qualification
        assert error.value.code == (
            "AGENT_RELEASE_ENV_BINDING_INVALID"
            if fault == "env_content"
            else "AGENT_RELEASE_RUNTIME_BINDING_INVALID"
        )


@pytest.mark.asyncio
async def test_future_price_cannot_enter_dispatch_reservation(monkeypatch):
    now = datetime(2026, 1, 1, tzinfo=UTC)
    row = _row()
    row.effective_at = now + timedelta(seconds=1)
    row.content_hash = pricing_snapshot_content_hash(row)
    key = SummaryJobKey(row.workspace_id, uuid4(), uuid4())
    job = SimpleNamespace(
        workspace_id=key.workspace_id,
        thread_id=key.thread_id,
        trigger_run_id=uuid4(),
        model_round=1,
        checkpoint_id="cp",
        checkpoint_ns="",
        checkpoint_model_round_count=0,
        checkpoint_binding_sha256="a" * 64,
        status="CLAIMED",
        lease_token="owner",
        lease_expires_at=now + timedelta(minutes=1),
        dispatch_id=None,
        budget_reserved=False,
        policy_spec={},
        model_spec={"provider": row.provider, "model": row.model},
    )
    session = Mock(
        begin=Mock(return_value=nullcontext()), scalar=AsyncMock(side_effect=[None, row])
    )
    service = SummaryJobService(lambda: nullcontext(session), snapshot_pricing=SnapshotPricing())
    monkeypatch.setattr(service, "_lock_job", AsyncMock(return_value=job))
    monkeypatch.setattr(service, "_trusted_dispatch_context", AsyncMock())
    payload = Mock(side_effect=AssertionError("future price reached reservation preparation"))
    monkeypatch.setattr(service, "_verified_request_payload", payload)
    with pytest.raises(SummaryServiceError) as error:
        await service.commit_dispatch_intent(
            key,
            lease_token="owner",
            pricing_snapshot_id=row.id,
            reserved_input_tokens=10,
            reserved_output_tokens=10,
            now=now,
        )
    assert error.value.code == "SUMMARY_PRICING_INVALID"
    payload.assert_not_called()
