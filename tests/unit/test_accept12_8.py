from types import SimpleNamespace as NS
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest

from packages.agent_runtime.release import AgentReleaseService
from packages.agent_runtime.release_contract import QualifiedRelease, ReleaseEvidence
from packages.control_plane.rbac import MANAGE_RELEASE
from packages.core.canonical.json_hash import canonical_json_hash
from packages.core.errors.exceptions import AgentHubError
from packages.evaluation.experiments import ExperimentService
from packages.evaluation.release_adapter import _variant
from tests.unit.test_arch2_publication import _legacy_evaluation, _replay


@pytest.mark.asyncio
@pytest.mark.parametrize("drift", [None, "run", "both", "schema", "manifest", "budget"])
async def test_release_projects_frozen_definition(drift):
    service = ExperimentService()
    variants = [
        NS(
            id=uuid4(),
            ordinal=i,
            label=str(i),
            agent_version_id=uuid4(),
            resolved_spec_hash="a" * 64,
            effective_knowledge_snapshots=[],
            pricing_snapshot_id=uuid4(),
            pricing_snapshot_hash="b" * 64,
            variant_metadata={},
            variant_hash="c" * 64,
        )
        for i in range(2)
    ]
    fields = dict(
        dataset_version_id=uuid4(),
        split="HOLDOUT",
        purpose="RELEASE",
        repetitions=1,
        evidence_level="FORMAL",
        execution_policy_version_id=None,
        profile_version_id=None,
        environment_profile_version_id=None,
        budget_policy={},
    )
    exp = NS(
        **fields,
        id=uuid4(),
        workspace_id=uuid4(),
        dataset_content_hash="d" * 64,
        dataset_schema_version=1,
        evaluator_manifest={},
        build_sha="a" * 40,
    )
    exp.spec_json = service._project_definition(exp, variants, {})
    exp.spec_hash = canonical_json_hash(exp.spec_json)
    run = NS(
        **fields,
        experiment_id=exp.id,
        experiment_spec_hash=exp.spec_hash,
        dataset_hash=exp.dataset_content_hash,
        git_commit=exp.build_sha,
    )
    if drift in ("both", "run"):
        run.git_commit = "b" * 40
    if drift == "both":
        exp.build_sha = run.git_commit
    if drift == "schema":
        exp.dataset_schema_version = 2
    if drift == "manifest":
        exp.evaluator_manifest = {"changed": True}
    if drift == "budget":
        run.budget_policy = {"changed": True}
    service.get_experiment = AsyncMock(return_value=exp)
    service.list_variants = AsyncMock(return_value=variants)
    service._validate_stored_variant = AsyncMock()
    service._check_knowledge_exclusions = AsyncMock(return_value=None)
    check = service.verify_release_variants(
        None, context=None, run=run, variant_ids=tuple(v.id for v in variants)
    )
    if drift:
        with pytest.raises(AgentHubError) as exc:
            await check
        assert exc.value.code in {
            "EVALUATION_EXPERIMENT_INTEGRITY_ERROR",
            "EXPERIMENT_REPRODUCIBILITY_VIOLATION",
        }
    else:
        assert await check == tuple(variants)


@pytest.mark.asyncio
async def test_version_column_must_match_original_json():
    ctx, raw, *_ = _legacy_evaluation()
    version = NS(
        id=uuid4(),
        workspace_id=UUID(ctx.workspace_id),
        spec_schema_version=2,
        resolved_spec=raw,
        resolved_spec_hash=canonical_json_hash(raw),
    )
    with pytest.raises(AgentHubError) as exc:
        await ExperimentService()._load_agent_version(
            NS(scalar=AsyncMock(return_value=version)), version.workspace_id, version.id
        )
    assert exc.value.code == "EVALUATION_AGENT_VERSION_INTEGRITY_ERROR"
    with pytest.raises(AgentHubError) as exc:
        AgentReleaseService._verified_spec(version)
    assert exc.value.code == "AGENT_VERSION_INTEGRITY_ERROR"


@pytest.mark.asyncio
@pytest.mark.parametrize("drift", [None, "members", "workspace", "gate"])
async def test_v1_freeze_replay_and_activate(drift):
    ctx, raw, rows, members, expected = _legacy_evaluation()
    ws = UUID(ctx.workspace_id)
    digest = canonical_json_hash(raw)
    freeze = NS(scalar=AsyncMock(side_effect=rows), execute=AsyncMock(side_effect=members))
    records = await ExperimentService()._freeze_knowledge(freeze, ctx, ws, raw)
    assert records == expected
    replay = NS(
        scalar=AsyncMock(side_effect=rows[::-1]), execute=AsyncMock(side_effect=members[::-1])
    )
    await _replay(replay, ctx, raw, records)
    if drift == "workspace":
        rows[0].workspace_id = uuid4()
    if drift == "members":
        members[0] = []
    if drift == "gate":
        records[0]["knowledge_base_id"] = str(uuid4())
    versions = [
        NS(
            id=uuid4(),
            workspace_id=ws,
            spec_schema_version=1,
            resolved_spec=raw,
            resolved_spec_hash=digest,
        )
        for _ in range(2)
    ]
    baseline, candidate = versions
    agent = NS(
        id=uuid4(), workspace_id=ws, active_version_id=baseline.id, release_gate_policy_id=uuid4()
    )
    ids = dict(run_id=uuid4(), comparison_id=uuid4(), decision_id=uuid4())
    variants = [
        _variant(
            NS(
                agent_version_id=v.id,
                resolved_spec_hash=digest,
                effective_knowledge_snapshots=records,
            )
        )
        for v in versions
    ]
    evidence = ReleaseEvidence(
        **ids,
        workspace_id=ws,
        policy_id=agent.release_gate_policy_id,
        baseline=variants[0],
        candidate=variants[1],
        facts_hash="a" * 64,
        assessment_hash="b" * 64,
    )
    port = NS(qualify=AsyncMock(return_value=QualifiedRelease(evidence, evidence.binding_hash())))
    service = AgentReleaseService(release_qualification=port)
    service._check_dependencies = AsyncMock()
    service._transition = AsyncMock()
    session = NS(
        scalar=AsyncMock(side_effect=[agent, None, *versions, *rows, *rows]),
        execute=AsyncMock(side_effect=members * 2),
    )
    actor = NS(workspace_id=str(ws), user_id=str(uuid4()), permissions={MANAGE_RELEASE})
    activate = service.activate(
        session,
        actor,
        agent.id,
        **ids,
        operation_id=uuid4(),
        expected_active_version_id=baseline.id,
        candidate_version_id=candidate.id,
        reason="test",
    )
    if drift:
        with pytest.raises(AgentHubError) as exc:
            await activate
        assert exc.value.code == "AGENT_RELEASE_SNAPSHOT_MISMATCH"
        service._transition.assert_not_awaited()
    else:
        await activate
        assert service._transition.await_args.kwargs["target_version_id"] == candidate.id
    assert canonical_json_hash(raw) == digest
