"""Native scoring and paired comparisons on in-memory case rows, without a database."""

from uuid import UUID, uuid4

import pytest

from packages.core.canonical.json_hash import canonical_json_hash
from packages.evaluation.execution_contract import MANIFEST_KEY, METRIC_NAMES, VERSION
from packages.evaluation.metrics import EvaluatorRegistry, compare_metric_values
from packages.evaluation.metrics_service import (
    EvaluationMetricsService,
    _metric_from_row,
    _metric_mismatch,
    _not_comparable_metric,
    _output_from_metric_rows,
)
from packages.evaluation.models import (
    EvaluationDatasetItem,
    EvaluationExperimentCaseResult,
    EvaluationExperimentVariant,
)
from packages.evaluation.reproducibility import default_evaluator_manifest
from packages.evaluation.trajectory import build_trajectory_observation

RECALL, MET, RECOVERY = METRIC_NAMES
WORKSPACE, RUN, BASE, NEXT = (UUID(int=i) for i in range(1, 5))
TARGET = canonical_json_hash({})
OK, FAIL = "SUCCEEDED", "FAILED"


def _service(enabled=True):
    manifest = default_evaluator_manifest(execution_outcomes=enabled)
    return EvaluationMetricsService(EvaluatorRegistry().for_manifest(manifest), manifest=manifest)


def _item(key, required=1):
    expected = {"tool_identity": "lookup", "arguments": {}}
    if required:
        expected["execution_contract"] = {
            "version": VERSION,
            "required": [{"tool": "lookup", "arguments_hash": TARGET} for _ in range(required)],
        }
    return EvaluationDatasetItem(
        id=uuid4(),
        workspace_id=WORKSPACE,
        case_key=key,
        category="TOOL",
        split="DEV",
        input={"request": key},
        expected=expected,
    )


def _row(item, *statuses, variant=BASE, repeat=0):
    # Separate proposal/execution batches establish a real order between attempts.
    steps = []
    for i, status in enumerate(statuses):
        common = dict(status=OK, tool_identities=["lookup"], arguments_hashes=[TARGET])
        steps.append(dict(kind="TOOL_PROPOSAL", **common))
        steps.append(
            dict(
                kind="TOOL_EXECUTE",
                **common,
                tool_results=[
                    dict(tool_call_id=f"call-{i}", tool_identity="lookup", status=status)
                ],
            )
        )
    observation = {}
    if steps:
        observation = build_trajectory_observation(
            steps=[*steps, dict(kind="FINISH", status=OK)],
            terminal={"status": OK},
            approvals=[],
            counters={"tool_call_count": len(statuses)},
        )
        observation.update(category="TOOL", tool_identity="lookup", arguments_hash=TARGET)
    case = EvaluationExperimentCaseResult(
        id=uuid4(),
        workspace_id=WORKSPACE,
        experiment_run_id=RUN,
        dataset_item_id=item.id,
        experiment_variant_id=variant,
        repetition_index=repeat,
        status=OK if steps else FAIL,
        observation=observation,
    )
    return case, item, EvaluationExperimentVariant(id=variant, workspace_id=WORKSPACE)


def _comparison(service, rows, name):
    records = service._metric_records(WORKSPACE, RUN, service._metrics_output(RUN, rows))
    variants = {
        row.experiment_variant_id: row
        for row in records
        if row.dimension == "VARIANT" and row.metric_name == name
    }
    assert _metric_mismatch(variants[BASE], variants[NEXT]) is None
    return compare_metric_values(
        _metric_from_row(variants[BASE]),
        _metric_from_row(variants[NEXT]),
        direction=service.registry.direction_for(name),
        paired=service._paired_metric_values(rows, {}, BASE, NEXT, name),
    )


def test_one_recovery_in_one_and_zero_in_nine_count_as_two_items():
    service = _service()
    rows = [_row(_item("short"), FAIL, OK), _row(_item("long", 9), *([FAIL] * 9))]
    raw = [
        service.registry.evaluate(item.category, item.expected, case.observation)
        for case, item, _ in rows
    ]
    for name in (RECALL, RECOVERY):
        assert [(r[name].numerator, r[name].denominator) for r in raw] == [(1, 1), (0, 9)]
    result = service._metrics_output(RUN, rows)
    restored = _output_from_metric_rows(RUN, service._metric_records(WORKSPACE, RUN, result))
    for output in (result, restored):
        for group in (output["overall"], output["variants"][str(BASE)]):
            for scope in (group, group["categories"]["TOOL"]):
                for name in METRIC_NAMES:
                    metric = scope[name]
                    assert metric["evaluator_version"] == VERSION
                    assert metric["status"] == "AVAILABLE" and metric["sample_count"] == 2
                    assert (metric["value"], metric["numerator"], metric["denominator"]) == (
                        0.5,
                        1,
                        2,
                    )


def test_macro_success_with_lost_repetition_carries_the_real_exposure_count():
    svc = _service()
    item = _item("partially visible")
    rows = [_row(item, OK), _row(item, repeat=1), _row(_item("legacy", 0), OK)]
    summary = svc._metrics_output(RUN, rows)
    restored = _output_from_metric_rows(RUN, svc._metric_records(WORKSPACE, RUN, summary))
    for output in (summary, restored):
        for group in (output["overall"], output["variants"][str(BASE)]):
            for scope in (group, group["categories"]["TOOL"]):
                for name in METRIC_NAMES:
                    metric = scope[name]
                    assert metric["value"] == (None if name == RECOVERY else 1.0)
                    assert metric["details"]["execution_coverage"] == {
                        "planned": 2,
                        "missing": 1,
                        "available": int(name != RECOVERY),
                        "not_applicable": int(name == RECOVERY),
                    }


def test_mixed_contract_availability_and_inapplicability():
    rows = [
        _row(_item("legacy", 0), FAIL, OK),
        _row(_item("no failure"), OK),
        _row(_item("missing")),
        _row(_item("failure"), FAIL),
    ]
    result = _service()._variant_metrics(rows)
    for name in METRIC_NAMES:
        metric = result[name]
        recovery = name == RECOVERY
        assert metric["details"] == {
            "execution_coverage": {
                "planned": 3,
                "available": 1 if recovery else 2,
                "missing": 1,
                "not_applicable": int(recovery),
            },
            "available_count": 1 if recovery else 2,
            "not_applicable_count": int(recovery),
            "not_available_count": 1,
        }
        assert metric["value"] == (0 if recovery else 0.5)
        assert metric["sample_count"] == metric["denominator"] == (1 if recovery else 2)
    # Compare the exact same observations against the historical evaluator.
    for _, item, _ in rows:
        item.expected.pop("execution_contract", None)
    historical = _service(False)._variant_metrics(rows)
    assert result["task_success"] == historical["task_success"]


@pytest.mark.parametrize("missing", [False, True])
def test_no_denominator_never_manufactures_zero(missing):
    row = _row(_item("missing")) if missing else _row(_item("clean"), OK)
    output = _service()._variant_metrics([row])
    for name in METRIC_NAMES if missing else (RECOVERY,):
        metric = output[name]
        assert metric["status"] == ("NOT_AVAILABLE" if missing else "NOT_APPLICABLE")
        assert metric["value"] is metric["numerator"] is metric["denominator"] is None
        assert metric["sample_count"] == 0


def test_old_split_stays_identical_and_cannot_score_a_new_contract():
    old, current = _service(False), _service()
    rows = [_row(_item("historical", 0), FAIL, OK)]
    historical = old._metrics_output(RUN, rows)
    assert historical == current._metrics_output(RUN, rows)
    assert set(METRIC_NAMES).isdisjoint(historical["overall"])
    rows[0][1].expected = _item("opt-in").expected
    with pytest.raises(ValueError, match="VERSION_MISMATCH"):
        old._metrics_output(RUN, rows)
    scored = current._metrics_output(RUN, rows)["overall"]
    assert scored["task_success"] == historical["overall"]["task_success"]
    for key, value in historical["overall"].items():
        if key != "categories":
            assert scored[key] == value
    manifest = default_evaluator_manifest(execution_outcomes=True)
    manifest["evaluator_versions"][MANIFEST_KEY] = "future"
    with pytest.raises(ValueError, match="VERSION_MISMATCH"):
        EvaluatorRegistry().for_manifest(manifest)


@pytest.mark.parametrize("name", METRIC_NAMES)
def test_pairing_collapses_repetitions_and_excludes_legacy(name):
    first, second, legacy = _item("first"), _item("second"), _item("old", 0)
    rows = []
    for repeat in (0, 1):
        rows.extend(
            [
                _row(first, FAIL, repeat=repeat),
                _row(first, FAIL, OK, variant=NEXT, repeat=repeat),
                _row(second, FAIL, OK, repeat=repeat),
                _row(second, FAIL, *([OK] if repeat else []), variant=NEXT, repeat=repeat),
                _row(legacy, FAIL, OK, repeat=repeat),
                _row(legacy, FAIL, variant=NEXT, repeat=repeat),
            ]
        )
    service = _service()
    comparison = _comparison(service, rows[::-1], name)
    assert comparison.status == "COMPLETE"
    assert comparison.applicable_pairs == 2 and comparison.missing_pairs == 0
    assert (comparison.paired_win, comparison.paired_loss, comparison.paired_tie) == (1, 1, 0)
    assert (comparison.baseline.value, comparison.candidate.value) == (0.5, 0.75)
    assert comparison.absolute_delta == 0.25 and comparison.relative_delta == 0.5


def test_missing_and_no_common_observations_are_not_wins():
    left, right, both = _item("left"), _item("right"), _item("both")
    rows = [
        _row(left, FAIL),
        _row(left, variant=NEXT),
        _row(right),
        _row(right, FAIL, OK, variant=NEXT),
    ]
    service = _service()
    unpaired = _comparison(service, rows, RECOVERY)
    assert unpaired.status == "NOT_COMPARABLE" and unpaired.reason == "no_applicable_pairs"
    assert unpaired.absolute_delta is unpaired.relative_delta is None
    assert unpaired.missing_pairs == 2 and unpaired.applicable_pairs == 0
    rows.extend([_row(both, FAIL), _row(both, FAIL, variant=NEXT)])
    partial = _comparison(service, rows, RECOVERY)
    assert partial.status == "INCOMPLETE"
    assert partial.applicable_pairs == partial.paired_tie == 1
    assert partial.missing_pairs == 2 and partial.paired_win == partial.paired_loss == 0
    assert partial.absolute_delta is partial.relative_delta is None


@pytest.mark.parametrize("name", METRIC_NAMES)
def test_partial_item_is_not_a_paired_gain(name):
    item = _item("incomplete")
    rows = [
        _row(item, FAIL),
        _row(item, FAIL, OK, variant=NEXT),
        _row(item, repeat=1),
        _row(item, FAIL, OK, variant=NEXT, repeat=1),
    ]
    comparison = _comparison(_service(), rows, name)
    assert comparison.status == "NOT_COMPARABLE"
    assert comparison.applicable_pairs == 0
    assert comparison.paired_win == 0
    assert comparison.absolute_delta is None


def test_persisted_evaluator_version_mismatch_suppresses_delta():
    service = _service()
    item = _item("version")
    rows = [_row(item, FAIL), _row(item, FAIL, OK, variant=NEXT)]
    before, after = [
        row
        for row in service._metric_records(WORKSPACE, RUN, service._metrics_output(RUN, rows))
        if row.dimension == "VARIANT" and row.metric_name == MET
    ]
    after.evaluator_version = "future"
    reason = _metric_mismatch(before, after)
    assert reason == "evaluator_version_mismatch"
    comparison = _not_comparable_metric(_metric_from_row(before), _metric_from_row(after), reason)
    assert comparison["status"] == "NOT_COMPARABLE"
    assert comparison["absolute_delta"] is comparison["relative_delta"] is None
    assert comparison["threshold_eligible"] is False


@pytest.mark.parametrize("name", METRIC_NAMES)
def test_disjoint_available_repetitions_do_not_create_a_paired_win(name):
    # plan/plan.md, Experiment Runner: pair by item AND repetition before reducing.
    item = _item("disjoint")
    rows = [
        _row(item, FAIL),
        _row(item, variant=NEXT),
        _row(item, repeat=1),
        _row(item, FAIL, OK, repeat=1, variant=NEXT),
    ]
    result = _comparison(_service(), rows, name)
    assert (result.status, result.applicable_pairs, result.paired_win, result.absolute_delta) == (
        "NOT_COMPARABLE",
        0,
        0,
        None,
    )
