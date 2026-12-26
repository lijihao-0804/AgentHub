from copy import deepcopy

import pytest

from scripts.ctx43_panel import digest
from scripts.ctx48_attestation import attest
from scripts.eval4_gateway import EvaluationLedger


def ballots():
    cases = []
    records = []
    for t in (1, 2):
        key = f"t{t}"
        view = dict(
            object="Item", events=[dict(id="e1", kind="source", text=f"甲{t}")], question="编号？"
        )
        cases.append(
            dict(
                **view, family="twin", gold=dict(action="answer", values=[str(t)], groups=[["e1"]])
            )
        )
        votes = [
            dict(
                reviewer=f"r{t}{j}",
                score=3,
                decision=dict(ticket=key, action="answer", value=str(t), refs=["e1"]),
            )
            for j in (1, 2)
        ]
        records.append(
            dict(
                ticket=key,
                projection=digest(dict(ticket=key, **view)),
                author="a1",
                source="simulated",
                votes=votes,
            )
        )
    return cases, records


def test_require_bound_decisions_not_just_vote_count():
    cases, items = ballots()
    assert attest(cases, items) == digest(items)
    for absent in (None, {}, items[:1], items[::-1]):
        with pytest.raises(ValueError):
            attest(cases, absent)
    for update in [dict(reviewer="a1"), dict(score=True), dict(reviewer="r21")]:
        rows = deepcopy(items)
        rows[0]["votes"][0].update(update)
        with pytest.raises(ValueError):
            attest(cases, rows)
    cases[0]["question"] = "其他主题"
    with pytest.raises(ValueError):
        attest(cases, items)


def test_dissent_requires_an_independent_matching_decision():
    cases, items = ballots()
    votes = items[0]["votes"]
    votes[0]["decision"]["value"] = "异议"
    with pytest.raises(ValueError):
        attest(cases, items)
    votes.append(dict(votes[1], reviewer="arbiter"))
    assert attest(cases, items) == digest(items)


def test_restart_keeps_unknown_charge_and_blocks_new_batch(tmp_path):
    settings = dict(short_context=True, reservation_fen=10)
    with EvaluationLedger(tmp_path, **settings) as old:
        old.require_clean_start()
        old.reserve("new", input_bytes=70, max_tokens=160)
    with EvaluationLedger(tmp_path, **settings) as reopened:
        with pytest.raises(ValueError, match="Unconfirmed"):
            reopened.require_clean_start()
        assert reopened.occupied() == 1
