"""Synthetic regression coverage across calibration, judgments, snapshots and observation."""

from datetime import UTC, datetime
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, MagicMock
from uuid import UUID, uuid4

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from packages.agent_runtime import runtime_service
from packages.control_plane.rbac import EVALUATION_RUN
from packages.core.canonical.json_hash import canonical_json_hash
from packages.core.errors.exceptions import AgentHubError
from packages.evaluation.experiments import ExperimentService
from packages.evaluation.history.service import ScoringRunService
from packages.evaluation.judge import FrozenJudgeProfile, judge_family_report
from packages.evaluation.metrics_service import EvaluationMetricsService
from packages.evaluation.online.terminal import observe
from packages.evaluation.reproducibility import default_evaluator_manifest, experiment_spec_hash
from packages.evaluation.scoring.case_profile import evaluate_profile_case
from packages.evaluation.scoring.contracts import score_result_projection
from packages.evaluation.scoring.identity import verify_profile_identity
from packages.evaluation.scoring.registry import profile_config_hash
from packages.evaluation.scoring.service import EvaluationProfileService
from packages.evaluation.statistics_service import _family_reports
from tests.unit.test_eval05_drift_worker import case as drift_case
from tests.unit.test_eval05_drift_worker import session as memory_session
from tests.unit.test_eval_regate_trial_snapshot_v3 import _calculate, _fixture

session = memory_session
case = drift_case


@pytest.mark.asyncio
async def test_slot_only_family_is_verified_even_without_general_judge():
    judge = FrozenJudgeProfile(
        "openai-compatible", "deepseek-v4-flash", 0, 128, 10, str(uuid4()), str(uuid4())
    )
    manifest = default_evaluator_manifest(interactive_version="interactive-v3")
    manifest["interactive_layer2"] = {"judge": default_evaluator_manifest(judge)}
    agent = NS(id=uuid4(), resolved_spec={"model": {"model": "deepseek-chat"}})
    variant = NS(
        agent_version_id=agent.id, resolved_spec_hash=canonical_json_hash(agent.resolved_spec)
    )
    db = AsyncMock()
    db.scalars.return_value = [agent]
    key = uuid4()
    reports = await _family_reports(db, uuid4(), manifest, {key: variant})
    assert reports[str(key)]["same_family_warning"]
    manifest["interactive_layer2"]["judge"]["judge_profile"]["model"] = "other"
    with pytest.raises(AgentHubError):
        judge_family_report("deepseek-chat", manifest)


@pytest.mark.asyncio
async def test_drift_blocks_ready_experiment_and_queued_rescore(case, session):
    c = case
    workspace = c.binding.workspace_id
    actor = c.binding.actor_id
    profiles = EvaluationProfileService(session)
    draft = await profiles.create_draft(
        workspace_id=workspace,
        created_by=actor,
        profile_id=UUID(c.run.judge_config["profile_id"]),
        config={"scorers": [{"id": "judge", "type": "SEMANTIC_JUDGE", "role": "REQUIRED"}]},
        evidence_requirements={
            "semantic_calibrations": {
                "judge": {"report_id": str(c.run.id), "report_hash": c.run.report_hash}
            }
        },
    )
    with pytest.raises(AgentHubError, match="calibrated"):
        await profiles.publish(workspace_id=workspace, version_id=draft.id)
    from apps.worker.tasks.judge_calibration import recheck
    from tests.unit.test_eval05_drift_worker import response

    c.generate.side_effect = [response("PASS"), response("REJECT")]
    assert await recheck(c.factory, c.binding) == "CALIBRATED"
    version = await profiles.publish(workspace_id=workspace, version_id=draft.id)
    identity = verify_profile_identity(version)
    assert (
        evaluate_profile_case(NS(expected={}), {"answer": "PASS"}, identity.config).task_success
        == "INCONCLUSIVE"
    )
    bound = {
        "version_id": str(version.id),
        "profile_hash": identity.profile_hash,
        "revision": version.revision,
    }
    spec = {"runtime": {"profile": bound}}
    experiment = NS(
        id=uuid4(),
        workspace_id=workspace,
        profile_version_id=version.id,
        execution_policy_version_id=None,
        status="READY",
        spec_json=spec,
        spec_hash=experiment_spec_hash(spec),
    )
    context = NS(workspace_id=str(workspace), permissions={EVALUATION_RUN})
    row = await c.service.get(c.run.id, lock=True)
    row.next_check_at = datetime.now(UTC)
    await session.commit()
    c.generate.side_effect = [response("PASS"), response("PASS")]
    assert await recheck(c.factory, c.binding) == "REJECTED"
    db = AsyncMock()
    db.scalar.side_effect = [experiment, version, await c.service.get(c.run.id)]
    with pytest.raises(AgentHubError, match="calibrated"):
        await ExperimentService().create_run(db, context=context, experiment_id=experiment.id)
    db.commit.assert_not_called()
    with pytest.raises(AgentHubError, match="calibrated"):
        await ScoringRunService(session)._frozen_profile(
            workspace_id=workspace, profile_id=version.id, expected_hash=identity.profile_hash
        )
    assert verify_profile_identity(version) == identity


@pytest.mark.parametrize("status", ["FAILED", "CANCELLED"])
def test_failed_execution_cannot_pass_from_partial_answer(status):
    scorer = {"id": "answer", "type": "EXACT_MATCH", "role": "REQUIRED"}
    version = NS(
        id=uuid4(),
        status="PUBLISHED",
        scorers=[scorer],
        aggregation="HARD_AND_WEIGHTED_SOFT",
        quality_weights={},
        quality_threshold=None,
        missing_policy="REQUIRED_UNKNOWN_IS_INCONCLUSIVE",
        evidence_requirements={},
        profile_hash=profile_config_hash({"scorers": [scorer]}),
    )
    identity = verify_profile_identity(version)
    item = NS(category="KNOWLEDGE_QA", expected={"answer": "correct"})
    service = EvaluationMetricsService()
    rows = [(NS(status=status, observation={"answer": "correct"}), item, NS(id=uuid4()))]
    for make in (service._profile_metric_records, service._profile_variant_metric_records):
        metrics = {r.metric_name: r for r in make(uuid4(), uuid4(), rows, version, identity)}
        assert metrics["profile_task_success_rate"].value == 0
        assert metrics["profile_inconclusive_rate"].value == 1
    result = evaluate_profile_case(item, {"answer": "correct"}, identity.config)
    trial = score_result_projection(result)
    assert trial["scorers"][0]["scorer_config_hash"] == identity.scorers[0].config_hash
    a, b, planned, snapshot = _fixture()
    snapshot["trial_snapshot"]["trials"][0]["execution_status"] = status
    assert _calculate(a, b, planned, snapshot)["paired"]["invalid_reason"] == "malformed_trial"


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["cancel", "force_cancel"])
async def test_direct_cancel_observed_only_after_commit(method, monkeypatch):
    service = object.__new__(runtime_service.AgentRunService)
    run = NS(
        id=uuid4(),
        workspace_id=uuid4(),
        thread_id=uuid4(),
        created_by=uuid4(),
        status="WAITING_APPROVAL",
    )
    origin = AsyncMock(return_value="API")
    service.run_governance = NS(restore_origin=origin)
    db = AsyncMock()
    db.scalar.side_effect = [run, None]
    service.session_factory = MagicMock()
    service.session_factory.return_value.__aenter__.return_value = db
    monkeypatch.setattr(runtime_service, "cancel_pending_in_session", AsyncMock())
    monkeypatch.setattr(runtime_service, "append_run_terminal_event", AsyncMock(return_value=None))
    monkeypatch.setattr(runtime_service, "_run_result", lambda row: row)
    seen = []
    service.terminal_observer = lambda w, r: seen.append((w, r, db.commit.await_count))
    ctx = NS(
        workspace_id=str(run.workspace_id),
        permissions={"agent_run"},
        request_id="test",
        execution_origin="API",
    )
    await getattr(service, method)(ctx, run_id=run.id)
    origin.assert_awaited_once_with(
        db, workspace_id=run.workspace_id, agent_run_id=run.id, actor_id=run.created_by
    )
    assert seen == [(run.workspace_id, run.id, 1)]
    ctx.execution_origin = "EVALUATION"
    service._observe_terminal(ctx, run)
    assert len(seen) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "excluded", ["pilot", "evaluation", "origin", "case", "turn", "prepare", None]
)
async def test_online_worker_rechecks_persisted_exclusions(excluded):
    workspace, run, thread = uuid4(), uuid4(), uuid4()
    engine = create_engine("sqlite://")
    with Session(engine) as sql:
        conn = sql.connection()
        conn.exec_driver_sql(
            "CREATE TABLE agent_runs "
            "(workspace_id,id,thread_id,status,started_at,completed_at,is_evaluation)"
        )
        conn.exec_driver_sql("CREATE TABLE evaluation_run_bindings (workspace_id,id,agent_run_id)")
        conn.exec_driver_sql("CREATE TABLE support_pilot_budgets (workspace_id)")
        for source, table in (
            ("case", "evaluation_experiment_case_results"),
            ("turn", "evaluation_interactive_episode_turns"),
        ):
            conn.exec_driver_sql(f"CREATE TABLE {table} (workspace_id,agent_run_id)")
            conn.exec_driver_sql(
                f"INSERT INTO {table} VALUES (?,?)",
                (workspace.hex if excluded == source else uuid4().hex, run.hex),
            )
        conn.exec_driver_sql(
            "CREATE TABLE run_steps (workspace_id,agent_run_id,kind,safe_metadata)"
        )
        conn.exec_driver_sql(
            "INSERT INTO run_steps VALUES (?,?,?,?)",
            (
                workspace.hex,
                run.hex,
                "PREPARE" if excluded == "prepare" else "MODEL",
                '{"evaluation":true}',
            ),
        )
        conn.exec_driver_sql(
            "INSERT INTO agent_runs VALUES (?,?,?,'SUCCEEDED','2026-01-01','2026-01-02',?)",
            (workspace.hex, run.hex, thread.hex, excluded == "origin"),
        )
        if excluded == "pilot":
            conn.exec_driver_sql("INSERT INTO support_pilot_budgets VALUES (?)", (workspace.hex,))
        if excluded == "evaluation":
            conn.exec_driver_sql(
                "INSERT INTO evaluation_run_bindings VALUES (?,?,?)",
                (workspace.hex, uuid4().hex, run.hex),
            )
        db = AsyncMock()
        db.execute.side_effect = sql.execute
        db.scalars.return_value = []
        await observe(db, workspace, run)
        assert db.scalars.await_count == int(excluded is None)
    engine.dispose()


@pytest.mark.asyncio
async def test_disabled_drift_actor_cannot_dispatch(case, session):
    from apps.worker.tasks.judge_calibration import recheck

    session.db.connection().exec_driver_sql("UPDATE users SET is_active=0")
    await session.commit()
    with pytest.raises(AgentHubError) as denied:
        await recheck(case.factory, case.binding)
    assert denied.value.status_code == 403
    case.generate.assert_not_awaited()


@pytest.mark.asyncio
async def test_comparison_and_holm_use_frozen_profile_pairs(monkeypatch):
    from packages.control_plane.rbac import EVALUATION_READ
    from packages.evaluation.statistics_service import EvaluationStatisticsService, comparison_tests

    scorers = [
        {"id": role, "type": "EXACT_MATCH", "role": role}
        for role in ("REQUIRED", "QUALITY", "SAFETY")
    ]
    config = {"scorers": scorers, "quality_weights": {"QUALITY": 1.0}}
    version = NS(
        id=uuid4(),
        status="PUBLISHED",
        scorers=scorers,
        aggregation="HARD_AND_WEIGHTED_SOFT",
        quality_weights=config["quality_weights"],
        quality_threshold=None,
        missing_policy="REQUIRED_UNKNOWN_IS_INCONCLUSIVE",
        evidence_requirements={},
        profile_hash=profile_config_hash(config),
    )
    spec = {
        "runtime": {
            "profile": {"version_id": str(version.id), "profile_hash": version.profile_hash}
        }
    }
    experiment = NS(
        id=uuid4(),
        spec_json=spec,
        spec_hash=experiment_spec_hash(spec),
        evaluator_manifest=default_evaluator_manifest(),
    )
    run = NS(
        id=uuid4(),
        profile_version_id=version.id,
        experiment_spec_hash=experiment.spec_hash,
        experiment_id=experiment.id,
        repetitions=1,
        split="HOLDOUT",
        purpose="RELEASE_GATE",
        evidence_level="L1",
    )
    a, b = uuid4(), uuid4()
    item = NS(id=uuid4(), category="KNOWLEDGE_QA", expected={"answer": "yes"}, case_key="example")
    rows = [
        (
            NS(id=uuid4(), status="SUCCEEDED", observation={"answer": answer}, repetition_index=0),
            item,
            NS(id=v, label=str(v)),
        )
        for v, answer in [(a, "yes"), (b, "no")]
    ]
    for key, result in [
        ("_load_run", run),
        ("_load_experiment", experiment),
        ("_load_and_validate_case_set", rows),
    ]:
        monkeypatch.setattr(EvaluationMetricsService, key, AsyncMock(return_value=result))
    db = AsyncMock()
    db.scalar.return_value = version
    workspace = uuid4()
    ctx = NS(workspace_id=str(workspace), permissions={EVALUATION_READ})
    metrics = EvaluationMetricsService()
    trials = await metrics._profile_trials(db, workspace, run, experiment, rows)
    assert metrics._paired_metric_values(rows, trials, a, b, "profile_task_success_rate") == [
        (1, 0)
    ]
    stats = EvaluationStatisticsService()
    report = await stats.compute(db, context=ctx, run_id=run.id)
    pair = await stats.paired_comparison(
        db, context=ctx, run_id=run.id, baseline_variant_id=a, candidate_variant_id=b
    )
    assert pair["metric_tests"] == comparison_tests(report, a, b)
    assert pair["metric_tests"]["profile_task_success_rate"]["discordant_pairs"] == 1
    rows[1][0].status = "FAILED"
    records = metrics._profile_metric_records(
        workspace, run.id, rows, version, verify_profile_identity(version)
    )
    by_name = {r.metric_name: r for r in records}
    assert by_name["profile_safety_fail_count"].status == "NOT_AVAILABLE"
    assert by_name["profile_quality_score_mean"].status == "NOT_AVAILABLE"
    assert by_name["profile_quality_coverage"].value == 0.5
    run.experiment_spec_hash = "changed"
    with pytest.raises(AgentHubError):
        await metrics._profile_trials(db, workspace, run, experiment, rows)


@pytest.mark.asyncio
async def test_reconciliation_continues_after_one_failed_send(monkeypatch, caplog):
    from packages.evaluation.scoring import dispatch

    db = AsyncMock()
    rows = [
        NS(workspace_id=uuid4(), id=uuid4(), metrics_snapshot={"dispatch_phase": "RUNNING"})
        for _ in range(2)
    ]
    db.scalars.return_value = rows
    publish = AsyncMock(side_effect=[RuntimeError("sensitive"), None])
    monkeypatch.setattr(dispatch, "publish", publish)
    broker = object()
    await dispatch.reconcile(db, broker)
    assert publish.await_count == 2
    publish.assert_awaited_with(broker, rows[1].workspace_id, rows[1].id)
    assert "sensitive" not in caplog.text
