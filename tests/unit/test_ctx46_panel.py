"""Independent synthetic panel tests."""

import json
from copy import deepcopy

import pytest

from scripts.ctx46_panel import attest


def _vote(reviewer, value="private-value"):
    return dict(action="answer", value=value, refs=["private-ref", "other"], reviewer=reviewer)


def _batch():
    gold = dict(
        action="answer", values=["private-value", "alias"], groups=[["other", "private-ref"]]
    )
    rows = [
        dict(domain="refund", family="private-family", gold=deepcopy(gold), side=i)
        for i in range(2)
    ]
    return rows, [[_vote(2), _vote(3)], [_vote(4), _vote(5)]], {}


def test_seal_is_private_stable_and_binds_all_inputs():
    rows, votes, decisions = _batch()
    votes[0][0]["refs"].reverse()
    votes[1][1]["value"] = "wrong"
    decisions[1] = _vote(6)
    before = deepcopy((rows, votes, decisions))
    report = attest(rows, votes, decisions)
    assert before == (rows, votes, decisions)
    assert report == attest(*before)
    assert report["agreements"] == report["disagreements"] == report["third_votes"] == 1
    assert report["initial_matches"] == 3 and report["matches"] == 4 and report["votes"] == 5
    assert "private" not in json.dumps(report)
    for obj, key, new in [
        (rows[0], "note", "changed"),
        (votes[0][1], "reviewer", 7),
        (decisions[1], "reviewer", 8),
    ]:
        obj[key] = new
        updated = attest(rows, votes, decisions)
        assert updated["sha256"] != report["sha256"]
        report = updated


@pytest.mark.parametrize("bad", [1, 2, 4, 0, 10, True, 3.0, "3", None])
def test_initial_reviewers(bad):
    rows, votes, decisions = _batch()
    votes[0][1]["reviewer"] = bad
    with pytest.raises(ValueError):
        attest(rows, votes, decisions)


@pytest.mark.parametrize("bad", [1, 2, 3, 4, 5, False, 10])
def test_third_excludes_author_and_both_sides(bad):
    rows, votes, decisions = _batch()
    votes[0][0]["value"] = "wrong"
    with pytest.raises(ValueError):
        attest(rows, votes, {0: _vote(bad)})


def test_two_third_votes_cannot_share_reviewer():
    rows, votes, _ = _batch()
    for pair in votes:
        pair[0]["refs"] = []
    with pytest.raises(ValueError):
        attest(rows, votes, {0: _vote(9), 1: _vote(9)})
    assert attest(rows, votes, {1: _vote(8), 0: _vote(9)})["matches"] == 4


@pytest.mark.parametrize("other", ["wrong", "another"])
def test_two_misses_cannot_be_rescued(other):
    rows, votes, _ = _batch()
    votes[0] = [_vote(2, "wrong"), _vote(3, other)]
    for decisions in ({}, {0: _vote(6)}):
        with pytest.raises(ValueError):
            attest(rows, votes, decisions)


def test_strict_disagreement_and_exact_refs():
    rows, votes, _ = _batch()
    for key in (0, False, "0", -1, 2):
        with pytest.raises(ValueError):
            attest(rows, votes, {key: _vote(6)})
    votes[0][0]["value"] = "alias"
    with pytest.raises(ValueError):
        attest(rows, votes, {})
    assert attest(rows, votes, {0: _vote(6)})["matches"] == 5
    for refs in (["other"], ["other", "private-ref", "extra"], ["other", "private-ref", "other"]):
        with pytest.raises(ValueError):
            attest(rows, votes, {0: dict(_vote(6), refs=refs)})


@pytest.mark.parametrize("action", ["unknown", "deny", "write", "check"])
def test_no_value_actions_and_empty_evidence_group(action):
    rows, votes, _ = _batch()
    rows[0]["gold"] = dict(action=action, values=[], groups=[[]])
    for v in votes[0]:
        v.update(action=action, value=None, refs=[])
    assert attest(rows, votes, {})["agreements"] == 2


@pytest.mark.parametrize("field", ["family", "domain", "gold"])
def test_missing_metadata_and_unpaired_family(field):
    rows, votes, _ = _batch()
    rows[1].pop(field)
    with pytest.raises(ValueError):
        attest(rows, votes, {})
    with pytest.raises(ValueError):
        attest(rows[:1], votes[:1], {})


def test_flat_long_and_author_mapping():
    rows = []
    votes = []
    for author, domain in enumerate(("refund", "research", "education", "memory", "ledger"), 1):
        for _ in range(32):
            row = _batch()[0][0]
            row.pop("family")
            row["domain"] = domain
            rows.append(row)
            votes.append([_vote(6), _vote(7)])
        votes[-1][0]["reviewer"] = author
    for n in (159, 160):
        with pytest.raises(ValueError):
            attest(rows[:n], votes[:n], {}, long=True)
    for i in range(31, 160, 32):
        votes[i][0]["reviewer"] = 6
    assert attest(rows, votes, {}, long=True)["votes"] == 320
    with pytest.raises(ValueError):
        attest(rows[:-1], votes[:-1], {}, long=True)
    with pytest.raises(ValueError):
        attest(rows, votes[:-1], {}, long=True)
    for i in range(31, 160, 32):
        votes[i][0]["reviewer"] = i // 32 + 1
        with pytest.raises(ValueError):
            attest(rows, votes, {}, long=True)
        votes[i][0]["reviewer"] = 6
