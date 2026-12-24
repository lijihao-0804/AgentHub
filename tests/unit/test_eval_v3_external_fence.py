"""Synthetic native/external boundaries, including pre-existing cached artifacts."""

import sqlite3
from contextlib import closing
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock
from uuid import UUID, uuid4

import pytest
from sqlalchemy.dialects import sqlite

from packages.core.errors.exceptions import AgentHubError
from packages.evaluation.ablation import EvaluationAblationService
from packages.evaluation.evidence_view import EvaluationEvidenceViewService
from packages.evaluation.history.service import ScoringRunService
from packages.evaluation.metrics_service import EvaluationMetricsService
from packages.evaluation.release_gate import EvaluationReleaseGateService
from packages.evaluation.scoring import dispatch
from packages.evaluation.statistics_service import EvaluationStatisticsService

pytestmark = pytest.mark.asyncio


def context():
    return NS(
        workspace_id=str(uuid4()),
        user_id=str(uuid4()),
        permissions={"evaluation_read", "evaluation_run", "manage_release"},
    )


@pytest.mark.parametrize(
    ("service", "method", "keys"),
    [
        (EvaluationMetricsService, "materialize_metrics", ""),
        (EvaluationMetricsService, "get_persisted_metrics", ""),
        (EvaluationMetricsService, "create_comparison", "baseline_variant_id candidate_variant_id"),
        (EvaluationMetricsService, "get_comparisons", ""),
        (EvaluationMetricsService, "get_comparison", "comparison_id"),
        (EvaluationStatisticsService, "compute", ""),
        (EvaluationStatisticsService, "failure_taxonomy", ""),
        (
            EvaluationStatisticsService,
            "paired_comparison",
            "baseline_variant_id candidate_variant_id",
        ),
        (EvaluationEvidenceViewService, "get_case_evidence", "case_id"),
        (EvaluationAblationService, "get_ablation", "comparison_id"),
        (EvaluationAblationService, "create_ablation", "comparison_id"),
        (EvaluationReleaseGateService, "create_decision", "comparison_id policy_id"),
        (EvaluationReleaseGateService, "list_decisions", "comparison_id"),
        (EvaluationReleaseGateService, "get_decision", "comparison_id policy_id"),
        (EvaluationReleaseGateService, "regate", "comparison_id policy_id supersedes_decision_id"),
    ],
)
async def test_native_services_reject_external_before_artifact_reuse(service, method, keys):
    source = NS(status="SUCCEEDED", purpose="RELEASE_GATE", split="HOLDOUT", external_execution={})
    session = AsyncMock()
    session.scalar.side_effect = [source, NS(status="PASS")]
    kwargs = {key: uuid4() for key in keys.split()}
    if method == "get_decision":
        kwargs["lock_for_activation"] = True
    with pytest.raises(AgentHubError) as err:
        await getattr(service(), method)(session, context=context(), run_id=uuid4(), **kwargs)
    assert err.value.code == "EVALUATION_EXTERNAL_RUN_UNSUPPORTED"
    assert err.value.status_code == 409
    session.commit.assert_not_awaited()
    session.add.assert_not_called()


@pytest.mark.parametrize("profile", [None, uuid4()])
async def test_rescore_cannot_create_revision_even_with_explicit_profile(profile):
    session = AsyncMock()
    session.scalar.return_value = NS(external_request_id=uuid4())
    with pytest.raises(AgentHubError) as err:
        await ScoringRunService(session).create_rescore(
            workspace_id=uuid4(),
            source_experiment_run_id=uuid4(),
            method_version="test",
            created_by=uuid4(),
            evidence_snapshot_hash="abc",
            profile_version_id=profile,
        )
    assert err.value.code == "EVALUATION_EXTERNAL_RUN_UNSUPPORTED"
    session.execute.assert_not_awaited()
    session.add.assert_not_called()


@pytest.mark.parametrize("state", ["PENDING", "COMPLETED"])
async def test_rescore_checks_source_even_for_completed_cache(state):
    session = AsyncMock()
    cached = NS(state=state, source_experiment_run_id=uuid4(), metrics_snapshot={"passed": True})
    session.scalar.side_effect = [cached, NS(external_execution={"channel": "VOICE"})]
    with pytest.raises(AgentHubError) as err:
        await ScoringRunService(session).execute_rescore(
            workspace_id=uuid4(), scoring_run_id=uuid4()
        )
    assert err.value.code == "EVALUATION_EXTERNAL_RUN_UNSUPPORTED"
    assert cached.metrics_snapshot == {"passed": True}
    session.flush.assert_not_awaited()


async def test_native_cache_and_permission_order_are_preserved():
    session = AsyncMock()
    native = NS(status="SUCCEEDED", external_execution=None, external_request_id=None)
    cached = NS(state="COMPLETED", source_experiment_run_id=uuid4())
    session.scalar.side_effect = [native, cached, native]
    ctx = context()
    ctx.permissions.clear()
    with pytest.raises(AgentHubError) as err:
        await EvaluationMetricsService().get_comparisons(session, context=ctx, run_id=uuid4())
    assert err.value.status_code == 403
    session.scalar.assert_not_awaited()
    assert await EvaluationMetricsService._load_run(session, uuid4(), uuid4()) is native
    assert (
        await ScoringRunService(session).execute_rescore(
            workspace_id=uuid4(), scoring_run_id=uuid4()
        )
        is cached
    )


async def test_external_case_summary_does_not_invoke_native_registry():
    session = AsyncMock()
    registry = Mock()
    run = NS(id=uuid4(), external_execution={"schema": "external-evaluation-v1"})
    experiment = NS(id=uuid4(), dataset_version_id=uuid4(), evaluator_manifest={})
    result = Mock()
    result.first.return_value = (run, experiment)
    session.execute.return_value = result
    item = NS(id=uuid4(), category="QA", case_key="synthetic")
    variant = NS(id=uuid4(), label="test")
    session.scalars.side_effect = [[item], [variant]]
    ctx = context()
    case = NS(
        id=uuid4(),
        workspace_id=UUID(ctx.workspace_id),
        experiment_run_id=run.id,
        dataset_item_id=item.id,
        experiment_variant_id=variant.id,
    )
    summaries = await EvaluationEvidenceViewService(registry).summarize_case_results(
        session, context=ctx, run_id=run.id, cases=[case]
    )
    assert summaries[case.id]["task_success"]["status"] == "NOT_AVAILABLE"
    registry.for_manifest.assert_not_called()


async def test_dispatch_query_only_returns_native_same_workspace_sources():
    session = AsyncMock()
    session.scalar.return_value = None
    workspace, scoring = uuid4(), uuid4()
    broker = Mock()
    with pytest.raises(AgentHubError) as err:
        await dispatch.dispatch(session, workspace, scoring, broker)
    assert err.value.status_code == 404
    broker.send_task.assert_not_called()
    query = session.scalar.call_args.args[0].with_only_columns(dispatch.Run.id)
    sql = str(query.compile(dialect=sqlite.dialect(), compile_kwargs={"literal_binds": True}))
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript("""
            CREATE TABLE evaluation_scoring_runs (id, workspace_id, source_experiment_run_id);
            CREATE TABLE evaluation_experiment_runs
                (id, workspace_id, external_execution, external_request_id);
        """)
        insert = "INSERT INTO evaluation_experiment_runs VALUES (1, ?, ?, ?)"
        db.execute(
            "INSERT INTO evaluation_scoring_runs VALUES (?, ?, 1)", (scoring.hex, workspace.hex)
        )
        for owner, plan, request in [
            (uuid4().hex, None, None),
            (workspace.hex, "{}", "id"),
            (workspace.hex, None, "id"),
        ]:
            db.execute(insert, (owner, plan, request))
            assert db.execute(sql).fetchall() == []
            db.execute("DELETE FROM evaluation_experiment_runs")
        db.execute(insert, (workspace.hex, None, None))
        assert db.execute(sql).fetchall() == [(scoring.hex,)]
