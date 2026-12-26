"""Aggregate synthetic retrieval observations only. No database or model calls."""

from copy import deepcopy
from types import SimpleNamespace as NS
from uuid import uuid4

import pytest

from packages.core.errors.exceptions import AgentHubError
from packages.evaluation.metrics import MetricAggregationKind, MetricDirection
from packages.evaluation.metrics_service import EvaluationMetricsService, _output_from_metric_rows

RATE = "runtime_complete_evidence_set_rate"
MACRO = "retrieval_component_macro_recall"
MICRO = "retrieval_component_micro_recall"
UNION = "retrieval_component_union_recall"
FINAL = "retrieval_final_evidence_coverage"
VISIBLE = "runtime_evidence_coverage"
LEFT = dict(knowledge_base_id="kb-a", snapshot_id="sa", snapshot_content_hash="ha")
RIGHT = dict(knowledge_base_id="kb-b", snapshot_id="sb", snapshot_content_hash="hb")


def _binding(ref, ids):
    return dict(**ref, candidate_chunk_ids=ids, final_chunk_ids=ids, candidate_top_k=5)


def _row(*, multi=False, visible=None):
    expected = dict(relevant_chunk_ids=["a", "b"])
    if multi:
        expected["relevant_chunk_ids_by_kb"] = {"kb-a": ["a"], "kb-b": ["b"]}
    item = NS(id=uuid4(), input={}, category="RETRIEVAL", expected=expected)
    refs = [LEFT, RIGHT] if multi else [LEFT]
    variant = NS(id=uuid4(), effective_knowledge_snapshots=deepcopy(refs))
    obs = _binding(LEFT, ["a", "b"])
    obs["observation_schema_version"] = 2
    if multi:
        obs["knowledge_bindings"] = [_binding(LEFT, ["a"]), _binding(RIGHT, ["b"])]
    if visible is not None:
        obs["model_context_chunk_ids"] = visible
    return NS(observation=obs, repetition_index=0), item, variant


def _metrics(*rows):
    records = EvaluationMetricsService()._retrieval_component_records(uuid4(), uuid4(), rows)
    result = {r.metric_name: r for r in records}
    assert len(records) == len(result)
    return result


@pytest.mark.parametrize("multi", [False, True])
@pytest.mark.parametrize("historical", [False, True])
def test_flat_and_nested_bind_by_kb_snapshot_not_list_position(multi, historical):
    row = _row(multi=multi, visible=["a", "b"])
    obs = row[0].observation
    if multi:
        obs["knowledge_bindings"].reverse()
    if historical:
        for source in [obs, *obs.get("knowledge_bindings", [])]:
            source.pop("snapshot_content_hash")
    before = deepcopy(row)
    records = _metrics(row)
    assert row == before
    for name in (MACRO, MICRO, UNION, FINAL, VISIBLE, RATE):
        assert records[name].value == 1
    assert records[MICRO].denominator == 2


def test_item_scoped_to_second_kb_only():
    case, item, variant = _row(multi=True)
    item.input["knowledge_base_id"] = "kb-b"
    case.observation = dict(_binding(RIGHT, ["b"]), model_context_chunk_ids=["b"])
    result = _metrics((case, item, variant))
    for name in (MACRO, MICRO, UNION, FINAL, RATE):
        assert result[name].value == 1
    assert result[MICRO].denominator == 1
    case.observation = _binding(LEFT, ["b"])
    with pytest.raises(AgentHubError):
        _metrics((case, item, variant))


@pytest.mark.parametrize("multi", [False, True])
@pytest.mark.parametrize(
    "field,value",
    [
        ("snapshot_id", "other"),
        ("snapshot_content_hash", "other"),
        ("knowledge_base_id", "foreign"),
        ("snapshot_id", None),
        ("snapshot_content_hash", None),
        ("snapshot_content_hash", ""),
        ("candidate_chunk_ids", "ab"),
        ("candidate_top_k", True),
    ],
)
def test_invalid_observation_rejected_before_credit(multi, field, value):
    row = _row(multi=multi, visible=["a", "b"])
    obs = row[0].observation
    source = obs["knowledge_bindings"][1] if multi else obs
    source[field] = value
    with pytest.raises(AgentHubError) as err:
        _metrics(row)
    assert err.value.code == "EVALUATION_RETRIEVAL_BINDING_MISMATCH"


@pytest.mark.parametrize(
    "fault", ["duplicate", "missing", "alias", "wrong_root", "swap", "duplicate_plan"]
)
def test_bad_union_does_not_fall_back_to_a_perfect_flat_projection(fault):
    case, item, variant = row = _row(multi=True, visible=["a", "b"])
    obs = case.observation
    rows = obs["knowledge_bindings"]
    if fault == "duplicate":
        rows.append(rows[0])
    elif fault == "missing":
        rows.pop()
    elif fault == "alias":
        rows[1]["kb_id"] = "kb-a"
    elif fault == "wrong_root":
        obs["snapshot_content_hash"] = "hb"
    elif fault == "swap":
        rows[0]["snapshot_id"], rows[1]["snapshot_id"] = "sb", "sa"
    else:
        variant.effective_knowledge_snapshots.append(LEFT)
    with pytest.raises(AgentHubError):
        _metrics(row)


def test_uncollected_stages_never_inferred_from_other_stages():
    row = _row()
    obs = row[0].observation
    obs.pop("final_chunk_ids")
    result = _metrics(row)
    assert result[UNION].value == 1
    for name in (FINAL, VISIBLE, RATE):
        assert result[name].status == "NOT_AVAILABLE"
        assert result[name].sample_count == 0
    obs.pop("candidate_chunk_ids")
    obs["final_chunk_ids"] = ["a", "b"]
    result = _metrics(row)
    assert result[FINAL].value == 1
    for name in (MACRO, MICRO, UNION, VISIBLE, RATE):
        assert result[name].value is None
    obs["context_chunk_ids"] = ["a", "b"]
    assert _metrics(row)[RATE].value == 1
    obs["model_context_chunk_ids"] = None
    assert _metrics(row)[RATE].value is None


def test_empty_is_measured_without_precision_or_legacy_fallback():
    row = _row(visible=[])
    obs = row[0].observation
    obs.update(final_chunk_ids=[], candidate_chunk_ids=[], context_chunk_ids=["a", "b"])
    result = _metrics(row)
    for name in (
        MACRO,
        MICRO,
        UNION,
        FINAL,
        VISIBLE,
        RATE,
        "runtime_evidence_recall",
        "retrieval_final_evidence_recall",
    ):
        assert result[name].value == 0 and result[name].sample_count > 0
    for name in ("runtime_evidence_precision", "retrieval_final_evidence_precision"):
        assert result[name].status == "NOT_AVAILABLE" and result[name].value is None


def test_candidate_top_k_is_applied_before_union():
    row = _row(visible=["a"])
    row[0].observation["candidate_top_k"] = 1
    result = _metrics(row)
    assert result[UNION].value == result[MACRO].value == result[MICRO].value == 0.5
    assert result[FINAL].value == 1
    assert result[RATE].value == 0


def test_runtime_rate_denominator_is_measured_context_only():
    case, item, variant = _row()
    rows = [(case, item, variant)]
    for n, ids in enumerate((["a", "a", "b"], ["b"], []), start=1):
        obs = dict(case.observation, model_context_chunk_ids=ids)
        rows.append((NS(observation=obs, repetition_index=n), item, variant))
    result = _metrics(*rows)
    rate = result[RATE]
    assert rate.numerator == 1 and rate.denominator == rate.sample_count == 3
    assert rate.value == pytest.approx(1 / 3)
    assert result[FINAL].sample_count == 4
    assert result["runtime_evidence_recall"].value == 0.5
    assert result["runtime_evidence_precision"].sample_count == 2


@pytest.mark.parametrize("ids,hit", [(["a", "c"], 0), (["a", "b"], 1), (["c", "d"], 1)])
def test_alternative_complete_sets_do_not_mix_hops(ids, hit):
    row = _row(visible=ids)
    row[1].expected.update(
        relevant_chunk_ids=["a", "b", "c", "d"], evidence_sets=[["a", "b"], ["c", "d"]]
    )
    row[0].observation.update(
        candidate_chunk_ids=["a", "b", "c", "d"], final_chunk_ids=["a", "b", "c", "d"]
    )
    result = _metrics(row)
    assert result[RATE].value == hit
    assert result[VISIBLE].value == 0


def test_metric_registered_and_unmatched_repetitions_do_not_create_paired_win():
    service = EvaluationMetricsService()
    definition = service.registry.definition_for(RATE)
    assert definition.direction == MetricDirection.HIGHER_IS_BETTER
    assert definition.aggregation_kind == MetricAggregationKind.RATE
    assert not definition.task_success_relevant
    case, item, baseline = _row(visible=["a", "b"])
    other, _, candidate = _row(visible=[])
    rows = [(case, item, baseline), (other, item, candidate)]

    def pairs():
        return service._paired_metric_values(rows, {}, baseline.id, candidate.id, RATE)

    assert pairs() == [(1, 0)]
    other.repetition_index = 1
    assert pairs() == [(None, None)]


def test_visible_set_rate_round_trip_without_rewriting_legacy_metrics():
    row = _row(visible=["a", "b"])
    records = _metrics(row)
    variant = str(row[2].id)
    current = _output_from_metric_rows(uuid4(), list(records.values()))["variants"][variant]
    assert current[RATE]["value"] == current[RATE]["numerator"] == current[RATE]["denominator"] == 1
    legacy = records[VISIBLE]
    legacy.evaluator_version = "retrieval-v3"
    old = _output_from_metric_rows(uuid4(), [legacy])["variants"][variant]
    assert old[VISIBLE]["evaluator_version"] == "retrieval-v3" and RATE not in old


def test_same_kb_two_snapshots_have_distinct_identity_but_one_kb_denominator():
    case, item, variant = row = _row(multi=True, visible=["a", "b"])
    item.expected["relevant_chunk_ids_by_kb"] = {"kb-a": ["a", "b"]}
    variant.effective_knowledge_snapshots[1]["knowledge_base_id"] = "kb-a"
    second = case.observation["knowledge_bindings"][1]
    second["knowledge_base_id"] = "kb-a"
    records = _metrics(row)
    assert records[MACRO].value == 1 and records[MICRO].denominator == 2
    second["snapshot_id"] = "sa"
    with pytest.raises(AgentHubError):
        _metrics(row)


def test_synthetic_unbound_and_failed_trials_cannot_supply_runtime_evidence():
    case, item, variant = _row()
    for obs in (
        None,
        {},
        dict(
            driver_kind="synthetic",
            candidate_chunk_ids=["a", "b"],
            final_chunk_ids=["a", "b"],
            model_context_chunk_ids=["a", "b"],
        ),
    ):
        case.observation = obs
        assert all(r.status == "NOT_AVAILABLE" for r in _metrics((case, item, variant)).values())


def _controlled_fixture():
    row = _row()
    row[0].observation = dict(
        driver_kind="controlled",
        observation_schema_version=2,
        category="RETRIEVAL",
        candidate_chunk_ids=["a", "b"],
        final_chunk_ids=["a", "b"],
        candidate_top_k=20,
        final_top_k=5,
        citation_ids=["a", "b"],
    )
    return row


@pytest.mark.parametrize("priced", [False, True])
def test_controlled_fixture_rankings_are_neither_hits_nor_misses(priced):
    fixture = _controlled_fixture()
    if priced:
        fixture[0].observation.update(
            model_attempts=[],
            model_attempt_collection_complete=True,
            aggregate_billing_complete=True,
            aggregate_tokens_complete=True,
            cost_status="KNOWN",
        )
    result = _metrics(fixture)
    assert result and all(r.status == "NOT_AVAILABLE" for r in result.values())
    case, item, _ = _row(visible=["a"])
    mixed = _metrics(fixture, (case, item, fixture[2]))
    assert mixed[MICRO].denominator == 2
    assert mixed[VISIBLE].sample_count == 1
    assert mixed[RATE].denominator == 1
    assert mixed[RATE].value == 0


@pytest.mark.parametrize(
    "extra",
    [
        {"driver_kind": "runtime"},
        {"knowledge_bindings": []},
        {"snapshot_id": "sa"},
        {"snapshot_content_hash": "ha"},
        {"driver_kind": "synthetic", "snapshot_content_hash": "ha"},
        {"knowledge_base_id": "kb-a"},
        {"model_context_chunk_ids": ["a"]},
        {"context_chunk_ids": ["a"]},
        {"field_sources": {"final_chunk_ids": "retrieval_trace.final"}},
        {"visible_chunk_digests": ["0" * 64]},
        {"agent_run_id": "unbound"},
        {"selection_chunk_ids": ["a"]},
        {"variant_hash": "unbound"},
        {**LEFT, "snapshot_content_hash": "other"},
    ],
)
def test_provenance_or_visibility_claim_cannot_use_fixture_exception(extra):
    row = _controlled_fixture()
    row[0].observation.update(extra)
    with pytest.raises(AgentHubError) as err:
        _metrics(row)
    assert err.value.status_code == 409
    assert err.value.code == "EVALUATION_RETRIEVAL_BINDING_MISMATCH"


def test_controlled_observation_with_frozen_binding_still_measured():
    row = _controlled_fixture()
    row[0].observation.update(LEFT)
    records = _metrics(row)
    assert records[MACRO].value == 1
    assert records[VISIBLE].status == "NOT_AVAILABLE"


def test_flattened_multi_kb_observation_cannot_hide_missing_second_binding():
    row = _row(multi=True, visible=["a", "b"])
    row[0].observation.pop("knowledge_bindings")
    with pytest.raises(AgentHubError):
        _metrics(row)
