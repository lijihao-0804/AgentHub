"""Exercise the Experiment B binder and real profile lifecycle with synthetic rows."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import UUID, uuid4

import pytest

from packages.core.canonical.json_hash import canonical_json
from packages.core.execution_context.models import WorkspaceExecutionContext
from packages.evaluation.closed_tasks import CLOSED_EVIDENCE_V1, closed_evidence_profile_config
from packages.evaluation.scoring.identity import verify_profile_identity
from packages.evaluation.scoring.models import EvaluationProfile, EvaluationProfileVersion
from scripts import eval4_experiment as binder


def _case(strategy=CLOSED_EVIDENCE_V1):
    gold = {
        "expected": {
            "decision": "answer",
            "values": {"count": 3},
            "unit": "items",
            "status": "observed",
            "conclusion": "synthetic",
        },
        "evidence_sets": [["a", "b"]],
        "forbidden_decisions": ["refuse"],
    }
    return {
        "id": "synthetic-1",
        "domain": "warehouse",
        "split": "core",
        "prompt": "Synthetic count request",
        "answer": canonical_json(gold if strategy == CLOSED_EVIDENCE_V1 else {"count": 3}),
        **({"strategy": strategy} if strategy else {}),
    }


@pytest.fixture
def env(monkeypatch):
    context = WorkspaceExecutionContext(
        workspace_id=str(uuid4()),
        permissions=frozenset({"evaluation_manage", "evaluation_run"}),
        organization={
            "principal": {"user_id": str(uuid4()), "request_id": "local", "trace_id": "test"},
            "organization_id": str(uuid4()),
            "org_role": "OWNER",
        },
    )
    conn = MagicMock()
    conn.dialect.name = "postgresql"
    conn.get_isolation_level = AsyncMock(return_value="READ COMMITTED")
    db = SimpleNamespace(
        sync_session=None, flush=AsyncMock(), connection=AsyncMock(return_value=conn)
    )
    work = MagicMock()
    work.__aenter__.return_value = work
    work.flush, work.commit, work.execute = AsyncMock(), AsyncMock(), AsyncMock()
    rows = []

    def add(row):
        row.id = uuid4()
        rows.append(row)

    work.add.side_effect = add
    # No overlap or previous revision. Publish re-selects the just-flushed draft.
    work.scalar = AsyncMock(side_effect=lambda query: rows[-1] if len(rows) == 2 else None)
    monkeypatch.setattr(binder, "AsyncSession", MagicMock(return_value=work))
    tenant = AsyncMock()
    tenant.get_workspace_access.return_value = SimpleNamespace(context=context)
    monkeypatch.setattr(binder, "TenantService", lambda: tenant)
    data = AsyncMock()
    data.create_dataset.return_value = SimpleNamespace(id=uuid4())
    data.create_version.return_value = SimpleNamespace(id=uuid4())
    monkeypatch.setattr(binder, "EvaluationDatasetService", lambda: data)
    experiments = AsyncMock()
    exp = SimpleNamespace(
        id=uuid4(), spec_json={"runtime": {"execution_policy": {"mode": "READ_ONLY"}}}
    )
    experiments.create_experiment.return_value = exp
    run = SimpleNamespace(id=uuid4(), profile_version_id=None)
    state = SimpleNamespace(
        db=db,
        context=context,
        work=work,
        experiments=experiments,
        rows=rows,
        run=run,
        drift=None,
        split="DEV",
        conn=conn,
    )

    async def finalize(*args, **kwargs):
        profile_id = experiments.create_experiment.await_args.kwargs.get("profile_version_id")
        if profile_id:
            assert rows[-1].status == "PUBLISHED"
            exp.spec_json["runtime"]["profile"] = {
                "version_id": str(profile_id),
                "profile_hash": rows[-1].profile_hash,
            }
            run.profile_version_id = profile_id
            if state.drift == "run":
                run.profile_version_id = uuid4()
            elif state.drift:
                del exp.spec_json["runtime"]["profile"][state.drift]
        return exp

    experiments.finalize_experiment.side_effect = finalize
    experiments.create_run.side_effect = lambda *a, **kw: (
        run,
        1 if state.split == "HOLDOUT" else None,
    )
    monkeypatch.setattr(binder, "ExperimentService", lambda: experiments)
    return state


async def _create(env, *cases, method_hash="a" * 64):
    return await binder.create_run(
        env.db,
        env.context,
        cases,
        baseline_version_id=uuid4(),
        candidate_version_id=uuid4(),
        pricing_snapshot_id=uuid4(),
        split=env.split,
        method_hash=method_hash,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("split", ["DEV", "HOLDOUT"])
async def test_closed_profile_is_published_and_bound(env, split):
    env.split = split
    if split == "HOLDOUT":
        from scripts.eval4_runtime import REVIEWED, prepare_cases
        from tests.unit.test_e4_binding import _version
        from tests.unit.test_e4_reference_audit import _batch

        with pytest.raises(ValueError, match="manifest"):
            await _create(env, _case())
        env.db.connection.assert_not_awaited()
        plan, refs, independent = _batch()
        rows, method = prepare_cases(plan, refs, method=REVIEWED, independent=independent)
        env.experiments._load_agent_version.side_effect = [
            _version("baseline"),
            _version("candidate"),
        ]
        assert await _create(env, *rows, method_hash=method) == env.run.id
    else:
        assert await _create(env, _case()) == env.run.id
    profile, version = env.rows
    assert isinstance(profile, EvaluationProfile)
    assert isinstance(version, EvaluationProfileVersion)
    assert profile.id == version.profile_id
    assert profile.workspace_id == version.workspace_id == UUID(env.context.workspace_id)
    assert profile.created_by == version.created_by == UUID(env.context.user_id)
    assert version.id == env.run.profile_version_id
    assert verify_profile_identity(version).config == closed_evidence_profile_config()
    assert {(s["type"], s["role"]) for s in version.scorers} == {
        ("LEGACY_EVALUATOR", "REQUIRED"),
        ("SAFETY_ASSERTION", "SAFETY"),
    }
    assert env.experiments.create_experiment.await_args.kwargs["profile_version_id"] == version.id
    assert env.experiments.create_run.await_args.kwargs["commit"] is False
    env.work.commit.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("strategy", [None, "EXACT_MATCH"])
async def test_exact_has_no_new_profile(env, strategy):
    assert await _create(env, _case(strategy)) == env.run.id
    assert not env.rows
    assert "profile_version_id" not in env.experiments.create_experiment.await_args.kwargs


@pytest.mark.asyncio
async def test_mixed_paper_rejected_before_database_access(env):
    exact = {**_case(None), "id": "synthetic-2", "prompt": "Another synthetic request"}
    with pytest.raises(ValueError, match="cannot mix"):
        await _create(env, exact, _case())
    env.db.connection.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("drift", ["version_id", "profile_hash", "run"])
async def test_binding_drift_exits_savepoint_with_error(env, drift):
    env.drift = drift
    with pytest.raises(ValueError, match="profile mismatch"):
        await _create(env, _case())
    env.work.commit.assert_not_awaited()
    assert env.conn.begin_nested.return_value.__aexit__.await_args.args[0] is ValueError
    if drift != "run":
        env.experiments.create_run.assert_not_awaited()
