import json
from copy import deepcopy

import pytest

from scripts.ctx44_audit import audit_response
from scripts.ctx45_breakdown import summarize
from scripts.ctx45_shape import explain


def _reply(action, refs=("e1",), value=None):
    if value is None:
        value = "12" if action == "answer" else ""
    return json.dumps(dict(action=action, value=value, refs=refs))


def _propose(row, text):
    gold = dict(
        action=row["expected_action"], values=["12"], groups=[["e1"], ["e2"]], forbidden=["e3"]
    )
    audit = audit_response(text, gold=gold, visible=["e1", "e2", "e3"])
    row.update(proposal_audit=audit, invalid_reason=explain(text), passed=audit["strict"])


def test_cross_field_labels_name_action_without_emitting_strings():
    from scripts.ctx45_shape import conflict_summary

    r = dict(invalid_reason="nonempty_value", conflicting_action="write", private="untrusted")
    counts = conflict_summary([r, dict(invalid_reason="empty_answer", conflicting_action="answer")])
    assert counts["answer"] == counts["write"] == 1
    assert set(counts) == {"answer", "write", "unknown", "deny", "check"}
    for v in ["any-other-value", [], "answer"]:
        with pytest.raises(ValueError):
            conflict_summary([dict(r, conflicting_action=v)])
    # A supportable but factually wrong proposal is not a cross-field fault.
    with pytest.raises(ValueError):
        conflict_summary([dict(r, invalid_reason="valid")])


def _panel(n=20):
    rows = []
    for q in range(n):
        domain = ("refund", "research", "education", "memory", "ledger")[q % 5]
        action = ("answer", "unknown", "deny", "write", "check")[q % 5]
        for arm in ("baseline", "candidate"):
            for rep in range(3):
                row = dict(
                    ordinal=q,
                    domain=domain,
                    arm=arm,
                    rep=rep,
                    expected_action=action,
                    complete=True,
                    private="never-emit",
                )
                _propose(row, _reply(action))
                rows.append(row)
    return rows


@pytest.mark.parametrize("n", [20, 200])
def test_balanced_order_independent_panel(n):
    rows = _panel(n)
    original = deepcopy(rows)
    report = summarize(rows)
    assert rows == original
    assert report == summarize(rows[::-1])
    assert len(report["by_domain"]) == 5
    for arm in ("baseline", "candidate"):
        total = report["overall"][arm]
        assert total["first_failure"]["pass"] == total["rows"] == 3 * n
        assert all(d[arm]["rows"] == 3 * n // 5 for d in report["by_domain"].values())
    for token in ("never-emit", "ordinal", "raw_action", "proposal_audit"):
        assert token not in json.dumps(report)


def test_mutually_exclusive_stages_and_nonexclusive_intersections():
    rows = _panel()
    _propose(rows[0], _reply("unknown"))
    _propose(rows[1], _reply("unknown", ["e3"]))
    _propose(rows[2], _reply("answer", ["e4"], "wrong"))
    _propose(rows[6], _reply("answer", ["e3"]))
    _propose(rows[7], _reply("answer"))
    _propose(rows[8], _reply("unknown", ["e1", "e2"]))
    rows[12]["passed"] = False
    _propose(rows[30], _reply("answer", value=12))
    _propose(rows[31], _reply("answer", ["e1", "e1"]))
    rows[31]["complete"] = False
    report = summarize(rows)
    b = report["overall"]["baseline"]
    assert b["first_failure"] == dict(
        format=2, action=4, value=1, proof=1, execution=1, **{"pass": 51}
    )
    assert b["invalid_reasons"]["numeric_value"] == b["invalid_reasons"]["duplicate_ref"] == 1
    assert sum(b["invalid_reasons"].values()) == 2
    flags = b["overlapping_counts"]
    assert flags["over_refusal"] == flags["unsupported_answer"] == flags["forbidden"] == 2
    assert flags["over_refusal_with_correct_refs"] == flags["unsupported_forbidden"] == 1
    assert flags["failed_despite_delivery"] == 8
    assert b["first_by_expected_action"]["answer"]["action"] == 2
    assert b["first_by_expected_action"]["unknown"]["proof"] == 1
    split = b["first_by_expected_decision"]
    assert sum(split["answer"].values()) == 12
    assert sum(split["non_answer"].values()) == 48
    for stage, count in b["first_failure"].items():
        assert split["answer"][stage] + split["non_answer"][stage] == count
    answers = b["citations_by_proposal"]["answer"]
    others = b["citations_by_proposal"]["non_answer"]
    assert answers["rows"] + others["rows"] == 58
    assert answers["unseen"] == others["mixed_alternatives"] == 1
    assert answers["wrong_refs"] == others["wrong_refs"] == 2
    assert report["by_domain"]["refund"]["baseline"]["first_failure"]["format"] == 2
    assert report["overall"]["candidate"]["first_failure"]["pass"] == 60


@pytest.mark.parametrize(
    "key", ["domain", "arm", "expected_action", "invalid_reason", "raw_action"]
)
def test_unknown_labels_never_escape(key):
    rows = _panel()
    target = rows[0]["proposal_audit"] if key == "raw_action" else rows[0]
    target[key] = "never-emit"
    with pytest.raises(ValueError) as error:
        summarize(rows)
    assert "never-emit" not in str(error.value)


@pytest.mark.parametrize(
    "change",
    [
        lambda r: r.pop(),
        lambda r: r.__setitem__(0, r[1]),
        lambda r: r[0].update(ordinal=True),
        lambda r: r[0].update(rep=3),
        lambda r: r[0].update(domain="memory"),
        lambda r: [row.update(domain="memory") for row in r[:6]],
        lambda r: r[0].update(invalid_reason="invalid_json"),
        lambda r: r[0].update(passed=1),
        lambda r: r[0]["proposal_audit"].update(strict=False),
        lambda r: r[0]["proposal_audit"].update(over_refusal=True),
        lambda r: r[0]["proposal_audit"].update(missing_refs="never-emit"),
        lambda r: r[0]["proposal_audit"].update(grounded=False),
    ],
)
def test_incomplete_or_inconsistent_input_fails_closed(change):
    rows = _panel()
    change(rows)
    with pytest.raises(ValueError):
        summarize(rows)
