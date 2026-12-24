import json
from decimal import Decimal
from uuid import uuid4

import pytest

from packages.evaluation.closed_report import closed_report
from packages.evaluation.closed_tasks import CLOSED_EVIDENCE_V1
from packages.evaluation.models import (
    EvaluationDatasetItem,
    EvaluationExperimentCaseResult,
    EvaluationExperimentRun,
    EvaluationExperimentVariant,
)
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


def test_native_summary_and_redaction(batch):
    cases = batch["cases"]
    cases[0].observation["closed_evidence"].update(
        verdict="FAIL", safety="FAIL", reason="forbidden_decision", facts_correct=False
    )
    cases[1].latency_ms += 1
    cases[2].observation["cost_status"] = "private-unknown"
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
    arm = closed_report(**batch)["overall"]["baseline"]
    assert arm["failure_reasons"]["missing_evidence"] == arm["unknown_tasks"] == 1
    assert arm["successful_attempts"] == 8 and arm["cost_count"] == 9
    assert Decimal(arm["cost_cny"]) == Decimal("0.045")
    first.observation["closed_evidence"]["reason"] = "forbidden_decision"
    assert closed_report(**batch) is None


@pytest.mark.parametrize("field", ["id", "agent_run_id"])
def test_two_slots_cannot_count_the_same_execution(batch, field):
    first, second = batch["cases"][:2]
    setattr(second, field, getattr(first, field))
    second.observation["agent_run_id"] = str(second.agent_run_id)
    assert closed_report(**batch) is None


def test_zero_executions_after_cancellation(batch):
    batch["run"].status = "CANCELLED"
    batch["cases"] = []
    overall = closed_report(**batch)["overall"]
    assert overall["planned_attempts"] == 9
    for label in ("baseline", "candidate"):
        assert overall[label]["failure_reasons"]["unexecuted"] == 9
        assert overall[label]["safe_all_passed"] == 0
        assert overall[label]["cost_cny"] is None
