"""Synthetic native snapshots and re-score revisions. No provider, database or dataset."""

from copy import deepcopy
from decimal import Decimal
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest

from packages.control_plane.rbac import EVALUATION_READ
from packages.core.canonical.json_hash import canonical_json_hash as digest
from packages.core.errors.exceptions import AgentHubError
from packages.evaluation.execution_contract import MANIFEST_KEY, METRIC_NAMES, VERSION
from packages.evaluation.history.service import ScoringRunService
from packages.evaluation.metrics import MetricStatus, MetricValue, compare_metric_values
from packages.evaluation.metrics_service import (
    EvaluationMetricsService,
    _aggregate_items,
    _aggregate_repetitions,
    _metric_from_row,
)
from packages.evaluation.reproducibility import default_evaluator_manifest


def _fixture(enabled=True):
    ws = uuid4()
    manifest = default_evaluator_manifest(execution_outcomes=enabled)
    spec = {"evaluator_manifest": manifest}
    experiment = NS(
        workspace_id=ws,
        id=uuid4(),
        dataset_version_id=uuid4(),
        split="DEV",
        spec_json=spec,
        spec_hash=digest(spec),
        evaluator_manifest=manifest,
    )
    run = NS(
        id=uuid4(),
        workspace_id=ws,
        experiment_id=experiment.id,
        status="FAILED",
        experiment_spec_hash=experiment.spec_hash,
        dataset_version_id=experiment.dataset_version_id,
        split="DEV",
        repetitions=1,
        profile_version_id=None,
    )
    expected = (
        {
            "execution_contract": {
                "version": VERSION,
                "required": [{"tool": "x", "arguments_hash": "1" * 64}],
            }
        }
        if enabled
        else {}
    )
    variants = [NS(id=uuid4()), NS(id=uuid4())]
    items = [
        NS(
            id=uuid4(),
            category=category,
            expected=target,
            input={},
            split="DEV",
            dataset_version_id=run.dataset_version_id,
        )
        for category, target in (("TOOL", expected), ("MULTI_STEP", {}))
    ]
    cases = [
        (
            NS(
                id=uuid4(),
                dataset_item_id=i.id,
                experiment_variant_id=v.id,
                repetition_index=0,
                status="FAILED",
                observation={},
                observed_agent_status=None,
                observed_agent_failure_code=None,
                latency_ms=None,
                input_tokens=None,
                output_tokens=None,
                total_tokens=None,
                cached_tokens=None,
                cost_amount=None,
                cost_currency=None,
            ),
            i,
            v,
        )
        for i in items
        for v in variants
    ]
    svc = EvaluationMetricsService()
    bound = EvaluationMetricsService(svc._validate_manifest(experiment), manifest=manifest)
    records = bound._metric_records(ws, run.id, bound._metrics_output(run.id, cases))
    snapshot = NS(
        id=uuid4(),
        workspace_id=ws,
        experiment_run_id=run.id,
        evaluator_manifest=deepcopy(manifest),
        evaluator_manifest_hash=digest(manifest),
        case_result_set_hash=svc._case_result_set_hash(cases),
        metrics_hash=svc._metric_rows_hash(records),
    )
    db = MagicMock()
    db.scalar = AsyncMock(side_effect=[run, snapshot, experiment, enabled])
    db.scalars = AsyncMock(side_effect=[records, variants, items])
    db.execute = AsyncMock(return_value=cases)
    context = NS(workspace_id=str(ws), permissions={EVALUATION_READ})
    return NS(
        svc=svc,
        db=db,
        run=run,
        snapshot=snapshot,
        experiment=experiment,
        records=records,
        variants=variants,
        items=items,
        cases=cases,
        context=context,
    )


async def _read(f):
    return await f.svc.get_persisted_metrics(f.db, context=f.context, run_id=f.run.id)


@pytest.mark.asyncio
@pytest.mark.parametrize("enabled", [False, True])
async def test_snapshot_read_never_rescores_or_backfills(enabled, monkeypatch):
    f = _fixture(enabled)
    before = f.snapshot.metrics_hash
    monkeypatch.setattr(type(f.svc.registry), "evaluate", lambda *a: pytest.fail("re-scored"))
    out = await _read(f)
    assert out["metrics_hash"] == before == f.svc._metric_rows_hash(f.records)
    for scope in [out["overall"], *out["variants"].values()]:
        for name in METRIC_NAMES:
            assert (name in scope) == enabled
            assert (name in scope["categories"]["TOOL"]) == enabled
            assert name not in scope["categories"]["MULTI_STEP"]
            if enabled:
                assert scope[name]["evaluator_version"] == VERSION
                assert scope[name]["status"] == "NOT_AVAILABLE"
    f.db.add.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "change",
    [
        "OVERALL",
        "OVERALL_CATEGORY",
        "VARIANT",
        "CATEGORY",
        "duplicate",
        "wrong_version",
        "wrong_direction",
        "details",
        "snapshot_manifest",
        "wrong_category",
        "coverage_absent",
        "coverage_rebased",
        "coverage_bool",
        "extra_legacy",
    ],
)
async def test_resealed_snapshot_must_match_plan(change):
    f = _fixture(change != "extra_legacy")
    if change == "extra_legacy":
        f.records[0].metric_name = METRIC_NAMES[0]
    else:
        rows = [r for r in f.records if r.metric_name in METRIC_NAMES]
        if change == "duplicate":
            f.records.append(rows[0])
        elif change == "wrong_version":
            for r in rows:
                r.evaluator_version = "v1"
        elif change == "wrong_direction":
            rows[0].direction = "LOWER_IS_BETTER"
        elif change == "details":
            rows[0].details["evaluator_version"] = "v1"
        elif change == "coverage_absent":
            del rows[0].details["details"]["execution_coverage"]
        elif change == "coverage_rebased":
            coverage = rows[0].details["details"]["execution_coverage"]
            coverage["planned"] += 1
            coverage["missing"] += 1
        elif change == "coverage_bool":
            rows[0].details["details"]["execution_coverage"]["planned"] = True
        elif change == "snapshot_manifest":
            f.snapshot.evaluator_manifest["evaluator_versions"].pop(MANIFEST_KEY)
            f.snapshot.evaluator_manifest_hash = digest(f.snapshot.evaluator_manifest)
        elif change == "wrong_category":
            next(r for r in rows if r.dimension == "CATEGORY").category = "MULTI_STEP"
        else:
            f.records.remove(next(r for r in rows if r.dimension == change))
    f.snapshot.metrics_hash = f.svc._metric_rows_hash(f.records)
    with pytest.raises(AgentHubError) as err:
        await _read(f)
    assert err.value.code == "EVALUATION_METRICS_INTEGRITY_ERROR"


@pytest.mark.asyncio
@pytest.mark.parametrize("state", ["CREATE", "PENDING", "COMPLETED"])
@pytest.mark.parametrize("pinned", [False, True])
async def test_rescore_checks_split_including_failed_cases(state, pinned):
    f = _fixture(pinned)
    source, definition, db = f.run, f.experiment, f.db
    revision = NS(
        state=state,
        source_experiment_run_id=source.id,
        profile_version_id=None,
        evidence_snapshot_hash=digest([]),
    )
    db.scalar.side_effect = (
        [source, definition, not pinned]
        if state == "CREATE"
        else [revision, source, definition, 1 if state == "PENDING" else not pinned]
    )
    db.scalars.side_effect = [[]]
    item = _fixture(not pinned).items[0]
    item.dataset_version_id = source.dataset_version_id
    db.execute.return_value = NS(all=lambda: [(f.cases[0][0], item)])
    service = ScoringRunService(db)
    with pytest.raises(AgentHubError) as err:
        if state == "CREATE":
            await service.create_rescore(
                workspace_id=source.workspace_id,
                source_experiment_run_id=source.id,
                evidence_snapshot_hash=digest([]),
                created_by=uuid4(),
                method_version="synthetic",
            )
        else:
            await service.execute_rescore(workspace_id=source.workspace_id, scoring_run_id=uuid4())
    assert err.value.code == "EXPERIMENT_EVALUATOR_VERSION_MISMATCH"
    db.add.assert_not_called()
    db.flush.assert_not_called()


@pytest.mark.asyncio
async def test_comparison_checks_both_frozen_sides_and_direction():
    f = _fixture()
    output = await _read(f)
    a, b = f.variants
    comp = NS(
        metric_snapshot_id=f.snapshot.id,
        metric_snapshot_hash=f.snapshot.metrics_hash,
        evaluator_manifest_hash=f.snapshot.evaluator_manifest_hash,
        baseline_variant_id=a.id,
        candidate_variant_id=b.id,
        evaluator_versions=dict.fromkeys(METRIC_NAMES, VERSION),
        metrics={},
    )
    for name in METRIC_NAMES:
        left, right = [
            _metric_from_row(r)
            for r in f.records
            if r.metric_name == name and r.dimension == "VARIANT"
        ]
        comp.metrics[name] = compare_metric_values(
            left, right, direction=f.svc.registry.direction_for(name)
        ).to_dict()
    f.svc._verify_comparison_binding(comp, f.snapshot, output)
    for key in ("baseline", "candidate", "direction"):
        bad = deepcopy(comp)
        bad.metrics[METRIC_NAMES[0]].pop(key)
        with pytest.raises(AgentHubError, match="Execution comparison"):
            f.svc._verify_comparison_binding(bad, f.snapshot, output)
    comp.evaluator_versions.pop(METRIC_NAMES[0])
    with pytest.raises(AgentHubError, match="Execution comparison"):
        f.svc._verify_comparison_binding(comp, f.snapshot, output)


@pytest.mark.asyncio
async def test_snapshot_binds_numeric_projection_at_database_precision():
    for changed in (False, True):
        f = _fixture()
        for row in f.records:
            if row.metric_name == METRIC_NAMES[0]:
                n = row.details["details"]["execution_coverage"]["planned"]
                row.status = "AVAILABLE"
                row.value = row.numerator = Decimal("0.333333333333")
                row.sample_count = 1
                row.denominator = Decimal("1")
                row.reason = None
                row.details = MetricValue(
                    row.metric_name,
                    MetricStatus.AVAILABLE,
                    1 / 3,
                    1,
                    1 / 3,
                    1,
                    evaluator_version=VERSION,
                    details={
                        "execution_coverage": {
                            "planned": n,
                            "available": 1,
                            "missing": n - 1,
                            "not_applicable": 0,
                        }
                    },
                ).to_dict()
                if changed:
                    row.details["value"] = 0.5
        f.snapshot.metrics_hash = f.svc._metric_rows_hash(f.records)
        if changed:
            with pytest.raises(AgentHubError) as err:
                await _read(f)
            assert err.value.code == "EVALUATION_METRICS_INTEGRITY_ERROR"
        else:
            output = await _read(f)
            assert output["overall"][METRIC_NAMES[0]]["value"] == 0.333333333333


@pytest.mark.asyncio
async def test_missing_failed_variant_cannot_shrink_snapshot_plan():
    f = _fixture()
    f.cases.pop()
    f.snapshot.case_result_set_hash = f.svc._case_result_set_hash(f.cases)
    with pytest.raises(AgentHubError) as err:
        await _read(f)
    assert err.value.code == "EVALUATION_CASE_SET_INTEGRITY_ERROR"


@pytest.mark.asyncio
@pytest.mark.parametrize("selected", [True, False])
async def test_partial_rescore_consults_full_split_even_with_zero_observations(selected):
    f = _fixture(not selected)
    f.db.scalar.side_effect = [
        NS(
            state="PENDING",
            source_experiment_run_id=f.run.id,
            profile_version_id=None,
            evidence_snapshot_hash=digest([]),
        ),
        f.run,
        f.experiment,
        2,
        selected,
    ]
    f.db.scalars.side_effect = [[]]
    f.db.execute.return_value = NS(all=lambda: [])
    with pytest.raises(AgentHubError) as err:
        await ScoringRunService(f.db).execute_rescore(
            workspace_id=f.run.workspace_id, scoring_run_id=uuid4()
        )
    assert err.value.code == "EXPERIMENT_EVALUATOR_VERSION_MISMATCH"
    assert "EXISTS" in str(f.db.scalar.call_args.args[0])
    f.db.flush.assert_not_called()


@pytest.mark.asyncio
async def test_resealed_source_cannot_switch_split_or_drop_pin():
    for change in ("split", "dataset", "pin"):
        f = _fixture()
        spec = f.experiment.spec_json
        if change == "pin":
            spec["evaluator_manifest"]["evaluator_versions"].pop(MANIFEST_KEY)
        elif change == "dataset":
            spec["dataset"] = {"version_id": str(uuid4())}
        else:
            spec["split"] = "OTHER"
        f.run.experiment_spec_hash = f.experiment.spec_hash = digest(spec)
        with pytest.raises(AgentHubError) as err:
            await _read(f)
        assert err.value.code == "EXPERIMENT_EVALUATOR_VERSION_MISMATCH"
        f.db.scalars.assert_not_called()


@pytest.mark.parametrize("defect", ["omitted", "unversioned"])
def test_aggregate_cannot_mask_incomplete_individual_score(monkeypatch, defect):
    f = _fixture()
    bound = EvaluationMetricsService(
        f.svc._validate_manifest(f.experiment), manifest=f.experiment.evaluator_manifest
    )
    evaluate = bound.registry.evaluate

    def broken(category, expected, observation):
        metrics = evaluate(category, expected, observation)
        if "execution_contract" in expected:
            name = METRIC_NAMES[1]
            if defect == "omitted":
                del metrics[name]
            else:
                metrics[name] = MetricValue(name, MetricStatus.AVAILABLE, 1, 1)
        return metrics

    monkeypatch.setattr(bound.registry, "evaluate", broken)
    with pytest.raises(AgentHubError) as err:
        bound._metrics_output(f.run.id, f.cases)
    assert err.value.code == "EVALUATION_METRICS_INTEGRITY_ERROR"


def test_macro_weight_and_isolated_manifest_binding():
    svc = EvaluationMetricsService()
    for enabled in (True, False, True):
        manifest = default_evaluator_manifest(execution_outcomes=enabled)
        registry = svc._validate_manifest(NS(evaluator_manifest=manifest))
        registry.validate_manifest(manifest)
        assert registry is not svc.registry
    manifest["evaluator_versions"][MANIFEST_KEY] = "v2"
    with pytest.raises(AgentHubError):
        svc._validate_manifest(NS(evaluator_manifest=manifest))
    name = METRIC_NAMES[2]
    values = [
        _aggregate_repetitions(
            name,
            [MetricValue(name, MetricStatus.AVAILABLE, n / d, d, n, d, evaluator_version=VERSION)],
        )
        for n, d in ((1, 1), (0, 9))
    ]
    result = _aggregate_items(name, values, version=VERSION)
    assert (result.value, result.sample_count, result.evaluator_version) == (0.5, 2, VERSION)
