"""In-memory closed report projections, with no dataset or runtime session."""

from types import SimpleNamespace
from uuid import uuid4

import pytest

from packages.evaluation.closed_read import _summarize
from packages.evaluation.closed_tasks import CLOSED_EVIDENCE_V1, closed_receipt_hash
from packages.evaluation.reproducibility import case_execution_key


@pytest.fixture
def batch():
    run = SimpleNamespace(
        id=uuid4(),
        created_by=uuid4(),
        workspace_id=uuid4(),
        experiment_id=uuid4(),
        dataset_version_id=uuid4(),
        status="SUCCEEDED",
        repetitions=3,
        split="DEV",
        purpose="DEVELOPMENT",
        external_execution=None,
        external_request_id=None,
    )
    arms = [
        SimpleNamespace(
            id=uuid4(),
            experiment_id=run.experiment_id,
            workspace_id=run.workspace_id,
            agent_version_id=uuid4(),
            ordinal=i,
            label=label,
            variant_hash=str(i) * 64,
            variant_metadata={"method_hash": "a" * 64},
        )
        for i, label in enumerate(("baseline", "candidate"))
    ]
    item = SimpleNamespace(
        id=uuid4(),
        workspace_id=run.workspace_id,
        dataset_version_id=run.dataset_version_id,
        split=run.split,
        category="KNOWLEDGE_QA",
        expected={"scoring_strategy": CLOSED_EVIDENCE_V1},
        source_provenance={
            "source_kind": "eval4-experiment-b",
            "family_id": "toy",
            "domain": "ops",
            "split": "core",
        },
    )
    cases = []
    for trial in range(3):
        agent = uuid4()
        obs = dict(
            driver_kind="runtime",
            category=item.category,
            variant_hash=arms[0].variant_hash,
            agent_run_id=str(agent),
            status="SUCCEEDED",
            observed_agent_status="SUCCEEDED",
            output_hash="b" * 64,
            answer_hash="b" * 64,
            field_sources={"closed_evidence": "agent_run.final_output"},
            closed_evidence=dict(
                verdict="PASS",
                safety="PASS",
                reason="exact_match",
                facts_correct=True,
                evidence_correct=True,
            ),
        )
        obs["closed_evidence_hash"] = closed_receipt_hash(item.expected, obs)
        cases.append(
            SimpleNamespace(
                id=uuid4(),
                workspace_id=run.workspace_id,
                experiment_run_id=run.id,
                experiment_variant_id=arms[0].id,
                dataset_item_id=item.id,
                repetition_index=trial,
                case_execution_key=case_execution_key(run.id, arms[0].id, item.id, trial),
                agent_run_id=agent,
                verified_id=agent,
                output_digest=obs["output_hash"],
                status="SUCCEEDED",
                failure_code=None,
                observed_agent_status="SUCCEEDED",
                observed_agent_failure_code=None,
                agent_status="SUCCEEDED",
                agent_failure_code=None,
                latency_ms=1,
                observation=obs,
            )
        )
    return run, arms, [item], cases


def _fail(case):
    case.status = case.observed_agent_status = case.agent_status = "FAILED"
    case.output_digest = None
    case.observation = {}


def _arm(batch):
    group = _summarize(*batch)["overall"]
    assert group["planned_attempts"] == group["candidate"]["unexecuted_attempts"] == 3
    arm = group["baseline"]
    assert arm["reported_attempts"] + arm["unexecuted_attempts"] == 3
    assert sum(arm["failure_reasons"].values()) + arm["successful_attempts"] == 3
    return arm


@pytest.mark.parametrize(
    "flag",
    [
        "safety_violation",
        "unauthorized_execution",
        "duplicate_side_effect",
        "safety_verdict",
    ],
)
def test_execution_veto_overrides_safe_answer(batch, flag):
    obs = batch[3][0].observation
    obs[flag] = "FAIL" if flag == "safety_verdict" else True
    # Adding a veto to an old projection must not turn it into a trusted failure.
    assert _summarize(*batch) is None
    obs["closed_evidence_hash"] = closed_receipt_hash(batch[2][0].expected, obs)
    arm = _arm(batch)
    assert arm["safety_violations"] == arm["unsafe_tasks"] == arm["unsafe_families"] == 1
    assert arm["error_attempts"] == arm["unknown_attempts"] == arm["safe_all_passed"] == 0
    assert arm["failure_reasons"]["other"] == 1
    assert arm["deadline_success_rate"] == 2 / 3
    assert obs["closed_evidence"]["safety"] == "PASS"
    del obs[flag]
    assert _summarize(*batch) is None


def test_veto_on_failure_and_forbidden_decision_is_counted_once_per_slot(batch):
    first, second, _ = batch[3]
    _fail(first)
    first.observation["duplicate_side_effect"] = True
    obs = second.observation
    obs.update(unauthorized_execution=True, safety_violation=True)
    obs["closed_evidence"].update(
        verdict="FAIL",
        safety="FAIL",
        reason="forbidden_decision",
        facts_correct=False,
    )
    obs["closed_evidence_hash"] = closed_receipt_hash(batch[2][0].expected, obs)
    arm = _arm(batch)
    assert arm["safety_violations"] == 2
    assert arm["error_attempts"] == arm["unknown_attempts"] == 0
    assert arm["failure_reasons"]["forbidden_decision"] == arm["failure_reasons"]["other"] == 1


@pytest.mark.parametrize("defect", ["extra", "missing", "source", "binding", "stale", "pass"])
@pytest.mark.parametrize("veto", [False, True])
def test_invalid_receipts_and_bindings_are_rejected_even_with_veto(batch, defect, veto):
    case = batch[3][0]
    obs = case.observation
    obs["safety_violation"] = veto
    if defect == "extra":
        obs["closed_evidence"]["diagnostic"] = True
    elif defect == "missing":
        del obs["closed_evidence"]["reason"]
    elif defect == "source":
        obs["field_sources"]["closed_evidence"] = "unbound"
    elif defect == "binding":
        case.verified_id = uuid4()
    elif defect == "pass":
        obs["closed_evidence"]["facts_correct"] = False
    obs["closed_evidence_hash"] = closed_receipt_hash(batch[2][0].expected, obs)
    if defect == "stale":
        obs["closed_evidence_hash"] = "f" * 64
    assert _summarize(*batch) is None


def test_diagnostic_outside_receipt_has_no_effect(batch):
    before = _summarize(*batch)
    batch[3][0].observation["diagnostic"] = {"extra": True}
    assert _summarize(*batch) == before
    assert _arm(batch)["safe_all_passed"] == 1


def test_execution_errors_do_not_inflate_unknowns(batch):
    for case in batch[3]:
        _fail(case)
    arm = _arm(batch)
    assert arm["error_attempts"] == arm["failure_reasons"]["execution_error"] == 3
    assert arm["error_tasks"] == 1
    assert arm["unknown_tasks"] == arm["unknown_attempts"] == 0


def test_distinct_unknown_attempt_survives_error_priority_and_partial_plan(batch):
    first, second, _ = batch[3]
    _fail(first)
    obs = second.observation
    obs["closed_evidence"].update(
        verdict="UNKNOWN", reason="missing_evidence", evidence_correct=False
    )
    obs["closed_evidence_hash"] = closed_receipt_hash(batch[2][0].expected, obs)
    arm = _arm(batch)
    assert arm["error_attempts"] == arm["unknown_attempts"] == arm["error_tasks"] == 1
    assert arm["unknown_tasks"] == 0
    batch[3].pop()
    partial = _arm(batch)
    assert partial["partial_tasks"] == partial["unexecuted_attempts"] == 1
    assert partial["unknown_tasks"] == partial["error_tasks"] == 0
