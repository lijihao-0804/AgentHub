from copy import deepcopy

import pytest

from scripts.ctx43_panel import answer, development
from scripts.ctx44_ballots import reconcile


def fixture():
    row = next(c for c in development() if len(c["gold"]["groups"]) > 1)
    votes = {k: ({k: 0}, [dict(ticket=k, **answer(row["gold"]))]) for k in ["r", "s"]}
    votes["s"][1][0]["refs"] = deepcopy(row["gold"]["groups"][1])
    return [row], ["a"], votes


def test_equal_results_need_not_mean_same_citations():
    cases, authors, votes = fixture()
    summary = reconcile(cases, authors, votes)
    assert summary == dict(
        votes=2, aligned=2, identical=0, same_decision=1, alternate_support=1, contested={}
    )
    votes["s"][1][0]["value"] = "其他结果"
    summary = reconcile(cases, authors, votes)
    assert summary["aligned"] == 1 and summary["contested"] == {"0": ["value"]}


@pytest.mark.parametrize("fault", ["author", "lost", "reused", "forged", "pair"])
def test_block_incomplete_or_contaminated_votes(fault):
    cases, authors, votes = fixture()
    if fault == "author":
        authors[0] = "r"
    if fault == "lost":
        votes.pop("s")
    if fault == "reused":
        votes["s"] = votes["r"]
    if fault == "forged":
        votes["s"][1][0]["refs"] = ["foreign"]
    if fault == "pair":
        cases += cases
        authors += authors
        votes["r"][0]["twin"] = 1
        votes["r"][1].append(dict(votes["r"][1][0], ticket="twin"))
    with pytest.raises(ValueError):
        reconcile(cases, authors, votes)
