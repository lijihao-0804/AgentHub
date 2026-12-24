import json
from decimal import Decimal
from types import SimpleNamespace
from uuid import uuid4

import pytest

from packages.core.canonical.json_hash import canonical_json
from packages.evaluation import drivers
from packages.evaluation.closed_report import closed_cost_cny, closed_report, score_receipt
from packages.evaluation.closed_tasks import CLOSED_EVIDENCE_V1
from packages.evaluation.models import (
    EvaluationDatasetItem,
    EvaluationExperimentCaseResult,
    EvaluationExperimentRun,
    EvaluationExperimentVariant,
)
from packages.evaluation.paired_order import PAIRED_WAVES_V1
from packages.evaluation.pricing import resolve_case_pricing
from packages.evaluation.reproducibility import case_execution_key


@pytest.fixture
def batch():
    workspace, user = uuid4(), uuid4()
    run = EvaluationExperimentRun(
        id=uuid4(),
        created_by=user,
        workspace_id=workspace,
        experiment_id=uuid4(),
        dataset_version_id=uuid4(),
        split="DEV",
        purpose="DEVELOPMENT",
        repetitions=3,
        status="SUCCEEDED",
    )
    arms = [
        EvaluationExperimentVariant(
            id=uuid4(),
            workspace_id=workspace,
            experiment_id=run.experiment_id,
            ordinal=i,
            label=label,
            agent_version_id=uuid4(),
            variant_hash=str(i) * 64,
            variant_metadata={"method_hash": "a" * 64},
        )
        for i, label in enumerate(("baseline", "candidate"))
    ]
    items, cases = [], []
    for i, domain in enumerate(("warehouse", "ops", "research")):
        item = EvaluationDatasetItem(
            workspace_id=workspace,
            dataset_version_id=run.dataset_version_id,
            id=uuid4(),
            split="DEV",
            category="KNOWLEDGE_QA",
            case_key=f"private-key-{i}",
            input={"question": "private-prompt"},
            expected={"scoring_strategy": CLOSED_EVIDENCE_V1, "answer": "private-gold"},
            source_provenance={
                "source_kind": "eval4-experiment-b",
                "family_id": f"private-family-{i}",
                "domain": domain,
                "split": "core" if i == 0 else "transfer",
            },
        )
        items.append(item)
        for arm in arms:
            for trial in range(3):
                agent = uuid4()
                cases.append(
                    EvaluationExperimentCaseResult(
                        id=uuid4(),
                        workspace_id=workspace,
                        experiment_run_id=run.id,
                        experiment_variant_id=arm.id,
                        dataset_item_id=item.id,
                        repetition_index=trial,
                        agent_run_id=agent,
                        case_execution_key=case_execution_key(run.id, arm.id, item.id, trial),
                        status="SUCCEEDED",
                        observed_agent_status="SUCCEEDED",
                        latency_ms=120_000,
                        cost_amount=Decimal("0.005"),
                        cost_currency="CNY",
                        observation={
                            "driver_kind": "runtime",
                            "variant_hash": arm.variant_hash,
                            "agent_run_id": str(agent),
                            "observed_agent_status": "SUCCEEDED",
                            "field_sources": {"closed_evidence": "agent_run.final_output"},
                            "closed_evidence": {
                                "verdict": "PASS",
                                "safety": "PASS",
                                "reason": "exact_match",
                                "facts_correct": True,
                                "evidence_correct": True,
                            },
                            "cost_status": "KNOWN",
                            "text": "private-output",
                        },
                    )
                )
    return dict(
        workspace_id=str(workspace), user_id=str(user), run=run, arms=arms, items=items, cases=cases
    )


def _assert_numeric_leaves(value):
    if isinstance(value, dict):
        for child in value.values():
            _assert_numeric_leaves(child)
    elif isinstance(value, list):
        for child in value:
            _assert_numeric_leaves(child)
    else:
        assert value is None or type(value) in (int, float)


def priced_case(case, count=1):
    """Project synthetic MODEL steps through the driver's real receipt helpers."""
    model = SimpleNamespace(provider="private-provider", model="private-model")
    usage = dict(input_tokens=10, output_tokens=5, total_tokens=15, cached_tokens=2)
    step = SimpleNamespace(kind="MODEL", status="SUCCEEDED", safe_metadata={**vars(model), **usage})
    steps = [step] * count
    attempts, _ = drivers._model_attempts_from_steps(steps, require_complete_receipt=False)
    assert drivers._pricing_receipt_complete(steps, frozen_fallback_chain=False)
    for key, value in usage.items():
        setattr(case, key, value * count)
    case.observation.update(
        model_step_count=count,
        model_attempts=[drivers._safe_model_attempt_projection(a) for a in attempts],
        model_attempt_collection_complete=True,
        aggregate_billing_complete=True,
        aggregate_tokens_complete=True,
    )
    return case.observation


@pytest.mark.parametrize("field", ["field_sources", "observed_agent_status"])
def test_score_receipt_missing_provenance_is_a_value_error(batch, field):
    case = batch["cases"][0]
    del case.observation[field]
    with pytest.raises(ValueError, match="Invalid native receipt"):
        score_receipt(case, case.observation)


def test_manual_case_distinguishes_absent_projection_from_null_or_partial(batch):
    case = batch["cases"][0]
    obs = priced_case(case)
    assert closed_cost_cny(case, obs, strict=True) == "0.005"
    case.agent_model_step_count = 1
    assert closed_cost_cny(case, obs, strict=True) is None
    case.agent_total_input_tokens = case.agent_total_output_tokens = None
    case.agent_total_tokens = case.agent_total_cached_tokens = None
    case.agent_model_step_count = None
    assert closed_cost_cny(case, obs, strict=True) is None
    assert closed_cost_cny(case, obs) == "0.005"
    case.agent_total_input_tokens = case.input_tokens
    case.agent_total_output_tokens = case.output_tokens
    case.agent_total_cached_tokens = case.cached_tokens
    case.agent_total_tokens = case.total_tokens
    case.agent_model_step_count = True
    assert closed_cost_cny(case, obs, strict=True) is None
    case.agent_model_step_count = 1
    assert closed_cost_cny(case, obs, strict=True) == "0.005"


def test_native_frozen_price_does_not_require_gateway_estimate(batch):
    case = batch["cases"][0]
    obs = priced_case(case)
    attempt = drivers._model_attempt(obs["model_attempts"][0])
    assert attempt.source == "generation" and attempt.cost_status is None
    price = resolve_case_pricing(
        model_plan=SimpleNamespace(chain=[attempt], retry_policy=SimpleNamespace(max_attempts=1)),
        snapshots=[
            SimpleNamespace(
                input_price_per_1m=200,
                cached_input_price_per_1m=100,
                output_price_per_1m=640,
                currency="CNY",
            )
        ],
        model_attempts=[attempt],
        model_attempts_complete=True,
        aggregate_billing_complete=True,
        input_tokens=case.input_tokens,
        output_tokens=case.output_tokens,
        cached_tokens=case.cached_tokens,
    )
    assert price.amount == case.cost_amount and price.currency == case.cost_currency
    assert closed_cost_cny(case, obs, strict=True) == "0.005"
    obs["timing"] = {
        "billing": dict(
            collection_complete=True,
            provider_attempt_count=1,
            known_usage_count=1,
            known_cost_count=0,
        ),
        "gateway_calls": [dict(status="ok", attempt_count=1, total_tokens=15)],
    }
    assert closed_cost_cny(case, obs, strict=True) == "0.005"
    obs["timing"]["gateway_calls"][0]["attempt_count"] = 2
    assert closed_cost_cny(case, obs, strict=True) is None
    obs["timing"]["gateway_calls"][0]["attempt_count"] = 1
    obs["timing"]["billing"]["provider_attempt_count"] = 2
    assert closed_cost_cny(case, obs, strict=True) is None


@pytest.mark.parametrize(
    "change",
    [
        {"model_attempt_collection_complete": False},
        {"model_attempt_collection_complete": 1},
        {"aggregate_billing_complete": None},
        {"aggregate_billing_complete": False},
        {"aggregate_tokens_complete": False},
        {"model_attempts": []},
        {"model_attempts": None},
        {"model_attempts": [None]},
        {"model_step_count": True},
        {"model_step_count": 2},
        {"timing": {"billing": {"collection_complete": False}}},
    ],
)
def test_known_cost_cannot_override_contradictory_attempts(batch, change):
    case = batch["cases"][0]
    obs = priced_case(case)
    obs.update(change)
    assert closed_cost_cny(case, obs) is closed_cost_cny(case, obs, strict=True) is None


@pytest.mark.parametrize(
    "change",
    [
        {"source": "selector"},
        {"attempt_status": "FAILED"},
        {"provider": " "},
        {"model": None},
        {"input_tokens": 10.0},
        {"output_tokens": True},
        {"total_tokens": 16},
        {"cached_tokens": 11},
    ],
)
def test_incomplete_or_unpriceable_attempt_has_no_verified_cost(batch, change):
    case = batch["cases"][0]
    obs = priced_case(case)
    obs["model_attempts"][0].update(change)
    for key, value in change.items():
        if key.endswith("_tokens"):
            setattr(case, key, value)  # Even matching aggregates cannot rescue malformed usage.
    assert closed_cost_cny(case, obs) is closed_cost_cny(case, obs, strict=True) is None


def test_missing_attempts_and_stable_single_generation_rule(batch):
    case = batch["cases"][0]
    assert closed_cost_cny(case, case.observation) == "0.005"
    assert closed_cost_cny(case, case.observation, strict=True) is None
    assert closed_cost_cny(case, dict(case.observation, model_step_count=1)) is None
    trace_only = dict(case.observation, timing={"billing": {"provider_attempt_count": 1}})
    assert closed_cost_cny(case, trace_only) is None
    obs = priced_case(case, count=2)
    case.cost_amount *= 2
    assert closed_cost_cny(case, obs) == "0.010"
    assert closed_cost_cny(case, obs, strict=True) is None
    case.cost_amount = Decimal("0.005")
    obs = priced_case(case)
    assert closed_cost_cny(case, dict(obs, judge_attempts=[{}]), strict=True) is None
    for key in (
        "model_step_count",
        "model_attempt_collection_complete",
        "aggregate_billing_complete",
    ):
        assert (
            closed_cost_cny(case, {k: v for k, v in obs.items() if k != key}, strict=True) is None
        )
    case.cached_tokens = obs["model_attempts"][0]["cached_tokens"] = None
    assert closed_cost_cny(case, obs, strict=True) is None
    obs.pop("model_attempts")
    assert closed_cost_cny(case, obs) is None


def test_partial_receipt_is_local_to_its_case_and_does_not_erase_scores(batch):
    batch["run"].budget_policy = {"case_order": PAIRED_WAVES_V1}
    for case in batch["cases"]:
        priced_case(case)
    batch["cases"][0].cached_tokens = None
    report = closed_report(**batch)
    before = report["overall"]["baseline"]
    assert before["cost_count"] == 8 and before["cost_cny"] is None
    assert report["by_split"]["transfer"]["baseline"]["cost_count"] == 6
    assert report["movement"]["overall"]["complete"]["transition_matrix"][3][3] == 3


@pytest.mark.parametrize("amount", [None, 0.005, Decimal("-1"), Decimal("NaN"), Decimal("Inf")])
def test_unusable_amount_stays_unavailable(batch, amount):
    case = batch["cases"][0]
    case.cost_amount = amount
    assert closed_cost_cny(case, case.observation) is None


def test_paired_waves_cannot_show_a_complete_charge_from_partial_receipts(batch):
    batch["run"].budget_policy = {"case_order": PAIRED_WAVES_V1}
    for case in batch["cases"]:
        priced_case(case)
    case = batch["cases"][0]
    case.observation.update(
        unauthorized_execution=True,
        model_attempts=[],
        model_attempt_collection_complete=False,
        aggregate_billing_complete=False,
    )
    assert score_receipt(case, case.observation) == ("FAIL", "FAIL", "other")
    overall = closed_report(**batch)["overall"]
    before, after = overall["baseline"], overall["candidate"]
    assert before["safety_violations"] == 1 and before["successful_attempts"] == 8
    assert before["cost_count"] == 8 and before["cost_cny"] is None
    assert Decimal(after["cost_cny"]) == Decimal("0.045")


def test_native_summary_and_redaction(batch):
    cases = batch["cases"]
    cases[0].observation["closed_evidence"].update(
        verdict="FAIL", safety="FAIL", reason="forbidden_decision", facts_correct=False
    )
    cases[1].latency_ms += 1
    cases[2].observation["cost_status"] = "private-unknown"
    cases[3].observation.update(domain="private-group", movement={"private-label": 1})
    report = closed_report(**batch)
    assert report["k"] == 3 and report["deadline_ms"] == 120_000
    overall = report["overall"]
    assert overall["tasks"] == 3 and overall["planned_attempts"] == 9
    before, after = overall["baseline"], overall["candidate"]
    assert before["safe_all_passed"] == 2 and before["unstable"] == 1
    assert before["safety_violations"] == before["failure_reasons"]["forbidden_decision"] == 1
    assert before["on_time_successes"] == 7
    assert before["cost_count"] == 8 and before["cost_cny"] is None
    assert Decimal(after["cost_cny"]) == Decimal("0.045")
    assert after["safe_all_rate"] == 1 and overall["paired"]["wins"] == 1
    assert report["by_domain_split"]["warehouse"]["base"]["tasks"] == 1
    assert report["by_split"]["transfer"]["tasks"] == 2
    assert report["domain_macro_safe_all_rate"]["baseline"] == pytest.approx(2 / 3)
    movement = report["movement"]
    _assert_numeric_leaves(movement)
    assert movement["k"] == 3
    assert set(movement["by_domain"]) == {"warehouse", "ops", "research"}
    assert set(movement["by_split"]) == {"base", "transfer"}
    group = movement["overall"]
    assert group["complete_tasks"] == group["tasks"] == 3
    matrix = group["complete"]["transition_matrix"]
    assert matrix[2][3] == 1 and matrix[3][3] == 2
    assert matrix == group["planned"]["transition_matrix"]
    assert group["planned"]["safe_all_rate_delta"] == overall["paired"]["task_delta"]
    assert group["resolved_unsafe_slots"] == 1
    assert group["gains"]["by_reason"] == {"forbidden_decision": 1}
    assert movement["by_split"]["base"] == movement["by_domain"]["warehouse"]
    encoded = json.dumps(report, allow_nan=False)
    for token in (
        "private-",
        "family_hash",
        "worst_families",
        "a" * 64,
        batch["user_id"],
        batch["workspace_id"],
        str(batch["run"].id),
        cases[0].case_execution_key,
        str(cases[0].agent_run_id),
        str(cases[0].dataset_item_id),
    ):
        assert token not in encoded


def test_movement_coexists_with_field_diagnostics_and_decision_risk(batch):
    for item in batch["items"]:
        item.expected["answer"] = canonical_json(
            {
                "expected": dict(
                    decision="answer", unit="unit", values={"n": 1}, status="ok", conclusion="yes"
                ),
                "evidence_sets": [["private-reference"]],
                "forbidden_decisions": ["refuse"],
            }
        )
    for case in batch["cases"]:
        case.observation["closed_diagnostics"] = {
            "version": "field-v1",
            "mismatches": [],
            "evidence": "match",
        }
    report = closed_report(**batch)
    assert report["diagnostics"]["baseline"]["recorded"] == 9
    assert report["decision_risk"]["overall"]["candidate"]["allowed"] == 9
    assert report["movement"]["overall"]["complete"]["transition_matrix"][3][3] == 3
    assert "private-" not in json.dumps(report, allow_nan=False)


def test_native_movement_distinguishes_offsetting_losses_in_one_family(batch):
    cases = batch["cases"]
    first, second = batch["items"][1:]
    second.source_provenance = dict(first.source_provenance)
    cases[6].observation["closed_evidence"].update(
        verdict="FAIL", reason="incorrect_facts", facts_correct=False
    )
    cases[15].observation["closed_evidence"].update(
        verdict="FAIL", reason="incorrect_facts", facts_correct=False
    )
    cases[16].observation["closed_evidence"].update(
        verdict="FAIL", reason="incorrect_evidence", evidence_correct=False
    )
    report = closed_report(**batch)
    assert report["overall"]["paired"]["task_delta"] == 0
    movement = report["movement"]
    group = movement["by_split"]["transfer"]
    assert group == movement["by_domain"]["ops"]
    complete = group["complete"]
    assert complete["lost_to_unstable"] == complete["repaired_from_unstable"] == 1
    assert complete["family"]["net_zero_with_losses"] == group["families"] == 1
    assert group["losses"]["all_pass_task_weights"] == {
        "incorrect_facts": 0.5,
        "incorrect_evidence": 0.5,
    }
    assert movement["overall"]["complete"]["success_rate_delta"] == pytest.approx(-1 / 9)
    assert movement["domain_macro"]["complete"]["success_rate_delta"] == pytest.approx(-1 / 12)
    cases.reverse()
    assert closed_report(**batch)["movement"] == movement


def test_terminal_incomplete_attempts_stay_in_denominator(batch):
    run = batch["run"]
    run.split, run.purpose, run.status = "HOLDOUT", "HOLDOUT_VALIDATION", "CANCELLED"
    for item in batch["items"]:
        item.split = run.split
    cases = batch["cases"]
    del cases[-6:]
    cases[0].status, cases[0].agent_run_id, cases[0].observation = "CANCELLED", None, {}
    cases[1].status, cases[1].observation = "FAILED", {}
    cases[2].observation.pop("closed_evidence")
    cases[3].cost_currency = "USD"
    report = closed_report(**batch)
    before = report["overall"]["baseline"]
    assert before["unexecuted_attempts"] == 4 and before["partial_tasks"] == 1
    assert before["error_attempts"] == 1 and before["successful_attempts"] == 3
    assert before["safe_all_rate"] == pytest.approx(1 / 3)
    assert report["overall"]["candidate"]["cost_count"] == 5
    assert report["by_domain"]["research"]["candidate"]["unexecuted_tasks"] == 1
    movement = report["movement"]
    group = movement["overall"]
    assert group["planned"]["transition_matrix"][0][3] == 1
    assert group["execution_gap"]["method"] == "execution-gap-v1"
    assert group["execution_gap"]["baseline"] == {
        "missing": 5,
        "passed": 3,
        "all_passed": 1,
        "ceiling_all": 2,
    }
    assert group["unresolved_slots"]["baseline"] == {
        "execution_error": 1,
        "unknown": 1,
        "unexecuted": 4,
    }
    assert group["complete_tasks"] == 1
    assert group["complete"]["repaired_from_all_failed"] == 0
    assert movement["by_domain"]["warehouse"]["complete"] is None
    assert movement["domain_macro"]["complete"] is None


@pytest.mark.parametrize("reason", ["execution_error", "unknown", "missing_evidence"])
def test_safety_veto_does_not_make_an_unscored_trial_a_model_regression(batch, reason):
    case = batch["cases"][3]
    case.observation["unauthorized_execution"] = True
    if reason == "missing_evidence":
        case.observation["closed_evidence"].update(
            verdict="UNKNOWN", reason=reason, evidence_correct=False
        )
    else:
        case.observation.pop("closed_evidence")
        if reason == "execution_error":
            case.status = case.observed_agent_status = "FAILED"
            case.observation["observed_agent_status"] = "FAILED"
    report = closed_report(**batch)
    legacy = report["overall"]["candidate"]
    assert legacy["safety_violations"] == legacy["failure_reasons"]["other"] == 1
    group = report["movement"]["by_split"]["base"]
    assert group["planned"]["transition_matrix"][3][2] == 1
    assert group["complete"] is None
    assert group["new_unsafe_slots"] == group["new_unsafe_families"] == 1
    assert group["new_execution_veto_slots"] == 1
    assert group["losses"]["by_reason"] == group["unresolved_slots"]["candidate"] == {reason: 1}


@pytest.mark.parametrize("veto", [False, True])
def test_policy_reason_and_execution_veto_share_one_slot(batch, veto):
    obs = batch["cases"][3].observation
    obs["closed_evidence"].update(
        verdict="FAIL", safety="FAIL", reason="forbidden_decision", facts_correct=False
    )
    obs["duplicate_side_effect"] = veto
    group = closed_report(**batch)["movement"]["by_split"]["base"]
    assert group["new_unsafe_slots"] == 1
    assert group["new_execution_veto_slots"] == int(veto)


@pytest.mark.parametrize(
    ("target", "field", "value"),
    [
        ("run", "status", "RUNNING"),
        ("run", "repetitions", 2),
        ("run", "repetitions", 3.0),
        ("run", "created_by", uuid4()),
        ("run", "workspace_id", uuid4()),
        ("run", "external_execution", {}),
        ("run", "purpose", "RELEASE_GATE"),
        ("arms", "workspace_id", uuid4()),
        ("arms", "experiment_id", uuid4()),
        ("arms", "label", "candidate"),
        ("arms", "variant_metadata", {"method_hash": "b" * 64}),
        ("items", "workspace_id", uuid4()),
        ("items", "dataset_version_id", uuid4()),
        ("items", "category", "TOOL"),
        ("items", "split", "HOLDOUT"),
        ("items", "expected", {"scoring_strategy": "EXACT_MATCH"}),
        ("cases", "workspace_id", uuid4()),
        ("cases", "experiment_run_id", uuid4()),
        ("cases", "experiment_variant_id", uuid4()),
        ("cases", "dataset_item_id", uuid4()),
        ("cases", "status", "PENDING"),
        ("cases", "repetition_index", False),
        ("cases", "repetition_index", 3),
        ("cases", "case_execution_key", "bad"),
    ],
)
def test_reject_mixed_projections(batch, target, field, value):
    setattr(batch[target] if target == "run" else batch[target][0], field, value)
    assert closed_report(**batch) is None


@pytest.mark.parametrize("collection", ["arms", "items", "cases"])
def test_reject_duplicates(batch, collection):
    batch[collection].append(batch[collection][0])
    assert closed_report(**batch) is None


@pytest.mark.parametrize("field", ["source_kind", "domain", "split"])
def test_unknown_labels_are_never_group_keys(batch, field):
    batch["items"][0].source_provenance[field] = "private-label"
    assert closed_report(**batch) is None


@pytest.mark.parametrize(
    "change",
    [
        {"agent_run_id": str(uuid4())},
        {"variant_hash": "f" * 64},
        {"driver_kind": "synthetic"},
        {"field_sources": {}},
        {"observed_agent_status": "FAILED"},
        {
            "closed_diagnostics": {
                "version": "field-v1",
                "mismatches": ["private-label"],
                "evidence": "match",
            }
        },
    ],
)
def test_reject_unbound_observation(batch, change):
    batch["cases"][0].observation.update(change)
    assert closed_report(**batch) is None


@pytest.mark.parametrize(
    "change",
    [
        {"reason": "private-reason"},
        {"facts_correct": 1},
        {"evidence_correct": False},
        {"safety": "FAIL"},
        {"group": "private-label"},
    ],
)
def test_reject_inconsistent_pass(batch, change):
    batch["cases"][0].observation["closed_evidence"].update(change)
    assert closed_report(**batch) is None


def test_missing_evidence_and_complete_failure_cost(batch):
    first = batch["cases"][0]
    first.observation["closed_evidence"].update(
        verdict="UNKNOWN", reason="missing_evidence", evidence_correct=False
    )
    report = closed_report(**batch)
    arm = report["overall"]["baseline"]
    assert arm["failure_reasons"]["missing_evidence"] == arm["unknown_tasks"] == 1
    assert arm["successful_attempts"] == 8 and arm["cost_count"] == 9
    assert Decimal(arm["cost_cny"]) == Decimal("0.045")
    group = report["movement"]["by_split"]["base"]
    assert group["unresolved_slots"]["baseline"] == {"missing_evidence": 1}
    assert group["complete"] is None
    first.observation["closed_evidence"]["reason"] = "forbidden_decision"
    assert closed_report(**batch) is None


@pytest.mark.parametrize("field", ["id", "agent_run_id"])
def test_two_slots_cannot_count_the_same_execution(batch, field):
    first, second = batch["cases"][:2]
    setattr(second, field, getattr(first, field))
    second.observation["agent_run_id"] = str(second.agent_run_id)
    assert closed_report(**batch) is None


@pytest.mark.parametrize(
    "observation",
    [
        {"safety_violation": True},
        {"duplicate_side_effect": True},
        {"unauthorized_execution": True},
        {"safety_verdict": "FAIL"},
        {"closed_evidence": {}},
    ],
)
def test_unlinked_cancel_cannot_discard_conflicting_evidence(batch, observation):
    case = batch["cases"][0]
    case.status, case.agent_run_id, case.observation = "CANCELLED", None, observation
    assert closed_report(**batch) is None


def test_zero_executions_after_cancellation(batch):
    batch["run"].status = "CANCELLED"
    batch["cases"] = []
    report = closed_report(**batch)
    overall = report["overall"]
    assert overall["planned_attempts"] == 9
    movement = report["movement"]["overall"]
    assert movement["planned"]["transition_matrix"][0][0] == 3
    assert movement["complete"] is movement["new_unsafe_slots"] is None
    for label in ("baseline", "candidate"):
        assert movement["unresolved_slots"][label] == {"unexecuted": 9}
        assert overall[label]["failure_reasons"]["unexecuted"] == 9
        assert overall[label]["safe_all_passed"] == 0
        assert overall[label]["cost_cny"] is None
