"""The paper is closed before the experiment makes a single call."""

from copy import deepcopy
from types import SimpleNamespace

import pytest

from packages.evaluation.closed_tasks import CLOSED_EVIDENCE_V1, parse_closed_gold
from scripts.eval4_development import development_cases
from scripts.eval4_experiment import _items
from scripts.eval4_runtime import _apply_native_guards, prepare_cases, project_results


@pytest.mark.parametrize("source", ["failure_code", "observed_agent_failure_code", "agent"])
def test_native_research_projection_refuses_error_columns_on_success(source):
    case = SimpleNamespace(
        failure_code=None,
        observed_agent_failure_code=None,
        observation={},
        status="SUCCEEDED",
        observed_agent_status="SUCCEEDED",
    )
    agent = SimpleNamespace(failure_code=None)
    if source == "agent":
        agent.failure_code = "MODEL_TIMEOUT"
    else:
        setattr(case, source, "UNEXPECTED_FAILURE")
    with pytest.raises(ValueError, match="contradicts native success"):
        _apply_native_guards(case, agent, {})


def test_unconfirmed_timeout_from_observed_run_is_not_a_model_answer():
    case = SimpleNamespace(
        failure_code=None,
        observed_agent_failure_code=None,
        observation={},
        status="SUCCEEDED",
        observed_agent_status="FAILED",
    )
    result = {}
    agent = SimpleNamespace(failure_code="MODEL_TIMEOUT", model_step_count=1)
    assert _apply_native_guards(case, agent, result) is None
    assert result["timed_out"] and result["verdict"] == "ERROR"


def test_closed_references_never_become_the_prompt():
    plan, gold = development_cases()
    before = deepcopy((plan, gold))
    rows, method = prepare_cases(plan, gold)
    assert before == (plan, gold)
    assert len(method) == 64
    for item, original, ref in zip(_items(rows, "DEV"), plan, gold, strict=True):
        assert item["input"] == {"question": original["prompt"]}
        assert item["expected"]["scoring_strategy"] == CLOSED_EVIDENCE_V1
        assert parse_closed_gold(item["expected"]["answer"]) == {
            k: v for k, v in ref.items() if k != "id"
        }
    plan[0]["prompt"] += "!"
    assert prepare_cases(plan, gold)[1] != method


@pytest.mark.parametrize(
    "issue",
    ["domain", "split", "family", "duplicate", "missing", "contradiction", "evidence", "format"],
)
def test_refuse_invalid_papers_before_launch(issue):
    plan, gold = deepcopy(development_cases())
    if issue in {"domain", "split"}:
        plan[0][issue] = "unexpected"
    elif issue == "family":
        plan[0]["family_id"] = plan[1]["family_id"]
    elif issue == "duplicate":
        gold[0]["id"] = gold[1]["id"]
    elif issue == "missing":
        gold.pop()
    elif issue == "contradiction":
        gold[0]["forbidden_decisions"] = [gold[0]["expected"]["decision"]]
    elif issue == "evidence":
        gold[0]["evidence_sets"] = []
    else:
        gold[0]["expected"]["extraneous"] = True
    with pytest.raises(ValueError):
        prepare_cases(plan, gold)


@pytest.mark.asyncio
async def test_unauthorized_experiment_never_reads_session():
    with pytest.raises(PermissionError):
        await project_results(
            None,
            context=SimpleNamespace(permissions={"evaluation_read"}),
            run_id=None,
            plan=[],
            references=[],
        )
