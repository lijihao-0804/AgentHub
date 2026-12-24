"""The paper is closed before the experiment makes a single call."""

from copy import deepcopy
from types import SimpleNamespace

import pytest

from packages.evaluation.closed_tasks import CLOSED_EVIDENCE_V1, parse_closed_gold
from scripts.eval4_development import development_cases
from scripts.eval4_experiment import _items
from scripts.eval4_runtime import prepare_cases, project_results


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
