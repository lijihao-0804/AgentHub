from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from packages.agent_runtime.frozen import FrozenKnowledgeBinding
from packages.agent_runtime.release import AgentReleaseService
from packages.agent_runtime.release_contract import (
    QualifiedRelease,
    ReleaseEvidence,
    ReleaseVariant,
)
from packages.control_plane.rbac import MANAGE_RELEASE
from packages.core.errors.exceptions import AgentHubError
from packages.evaluation.release_adapter import _variant


@pytest.mark.parametrize(
    ("mode", "mismatch", "failure"),
    [
        ("PINNED", None, None),
        ("PINNED", "snapshot", "AGENT_RELEASE_SNAPSHOT_MISMATCH"),
        ("PINNED", "variant", "AGENT_RELEASE_VARIANT_MISMATCH"),
        ("LATEST", None, "AGENT_RELEASE_KNOWLEDGE_NOT_PINNED"),
    ],
)
def test_gate_must_bind_the_same_version_and_published_snapshot(mode, mismatch, failure) -> None:
    version_id, base_id, snapshot_id = uuid4(), uuid4(), uuid4()
    version = SimpleNamespace(id=version_id, resolved_spec_hash="a" * 64)
    spec = SimpleNamespace(
        knowledge_bindings=(FrozenKnowledgeBinding(base_id, mode, snapshot_id, "b" * 64),)
    )
    variant = SimpleNamespace(
        agent_version_id=uuid4() if mismatch == "variant" else version_id,
        resolved_spec_hash=version.resolved_spec_hash,
        effective_knowledge_snapshots=[
            {
                "knowledge_base_id": str(base_id),
                "binding_mode": "PINNED",
                "snapshot_id": str(uuid4() if mismatch == "snapshot" else snapshot_id),
                "snapshot_content_hash": "b" * 64,
            }
        ],
    )
    variant = _variant(variant)
    if failure is None:
        AgentReleaseService._verify_variant(version, spec, variant)
    else:
        with pytest.raises(AgentHubError) as problem:
            AgentReleaseService._verify_variant(version, spec, variant)
        assert problem.value.code == failure


@pytest.mark.parametrize(
    "field",
    [
        "workspace_id",
        "policy_id",
        "run_id",
        "comparison_id",
        "decision_id",
        "baseline",
        "candidate",
        "assessment_hash",
        "facts_hash",
    ],
)
def test_activation_rejects_misbound_or_changed_qualification(field):
    ids = {
        key: uuid4()
        for key in ("workspace_id", "policy_id", "run_id", "comparison_id", "decision_id")
    }
    evidence = ReleaseEvidence(
        **ids,
        baseline=ReleaseVariant(uuid4(), "a" * 64, "b" * 64),
        candidate=ReleaseVariant(uuid4(), "c" * 64, "d" * 64),
        assessment_hash="e" * 64,
        facts_hash="f" * 64,
    )
    result = QualifiedRelease(evidence, evidence.binding_hash())
    assert AgentReleaseService._verified_evidence(result, **ids) == evidence
    if field in ids:
        ids[field] = uuid4()
    else:
        change = {"baseline": evidence.candidate, "candidate": evidence.baseline}.get(
            field, "0" * 64
        )
        result = replace(result, evidence=replace(evidence, **{field: change}))
    with pytest.raises(AgentHubError) as exc:
        AgentReleaseService._verified_evidence(result, **ids)
    assert exc.value.code == "AGENT_RELEASE_QUALIFICATION_MISMATCH"


@pytest.mark.asyncio
@pytest.mark.parametrize("enable", [True, False])
async def test_missing_qualification_cannot_change_release(enable):
    workspace, agent_id, baseline, candidate, policy = (uuid4() for _ in range(5))
    context = SimpleNamespace(
        workspace_id=str(workspace), user_id=str(uuid4()), permissions={MANAGE_RELEASE}
    )
    agent = SimpleNamespace(
        workspace_id=workspace,
        id=agent_id,
        active_version_id=baseline,
        release_gate_policy_id=None if enable else policy,
    )
    session = SimpleNamespace(
        scalar=AsyncMock(side_effect=[agent, None, object(), object()]), commit=AsyncMock()
    )
    service = AgentReleaseService()
    with pytest.raises(AgentHubError) as exc:
        if enable:
            await service.enable(session, context, agent_id, policy_id=policy)
        else:
            await service.activate(
                session,
                context,
                agent_id,
                operation_id=uuid4(),
                expected_active_version_id=baseline,
                candidate_version_id=candidate,
                run_id=uuid4(),
                comparison_id=uuid4(),
                decision_id=uuid4(),
                reason="test",
            )
    assert exc.value.code == "AGENT_RELEASE_QUALIFICATION_UNAVAILABLE"
    assert agent.active_version_id == baseline
    assert agent.release_gate_policy_id == (None if enable else policy)
    session.commit.assert_not_awaited()
