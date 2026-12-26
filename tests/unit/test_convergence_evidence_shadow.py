"""Synthetic, closed-world facts. No retrieval, model, or candidate answer key."""

from copy import deepcopy

import pytest

from packages.agent_runtime.context.evidence_shadow import shadow

_SCOPE = dict(workspace="lab", actor="reviewer", object_id="parcel")
_PASS = dict(
    ready=True, admissible=True, minimal=True, values_match=True, all_bound=True, refused=False
)
_DENY = {key: key == "refused" for key in _PASS}


def _row(key, slot="mass", value="8 kg", **changes):
    return (
        dict(_SCOPE, id=key, slot=slot, value=value, version=1, effective=3, state="issued")
        | changes
    )


def _check(records, **changes):
    options = (
        dict(
            _SCOPE, as_of=5, routes=[["mass"]], visible=["a"], cited=["a"], claims={"mass": "8 kg"}
        )
        | changes
    )
    before = deepcopy((records, options))
    result = shadow(records, **options)
    assert before == (records, options)
    assert result.keys() == _PASS.keys()
    assert all(type(value) is bool for value in result.values())
    assert result["refused"] is not result["all_bound"]
    return result


@pytest.mark.parametrize("field", _SCOPE)
def test_reused_id_is_scoped_before_value_lookup(field):
    own = _row("a")
    foreign = _row("a", value="9 kg", **{field: "other"})
    for rows in ([own, foreign], [foreign, own]):
        assert _check(rows) == _PASS
        assert _check(rows, claims={"mass": "9 kg"})["refused"]
    assert _check([foreign]) == _check([]) == _DENY


@pytest.mark.parametrize(
    "claims",
    [
        {"mass": "8 g"},
        {"mass": "8000 g"},
        {"mass": "8 kg "},
        {"mass": "-8 kg"},
        {"mass": "a"},
        {"limit": "8 kg"},
        {"mass": "8 kg", "limit": "8 kg"},
        {},
        {"mass": 8},
        None,
    ],
)
def test_right_citation_does_not_prove_a_wrong_value_or_field(claims):
    assert _check([_row("a")], claims=claims) == dict(
        _PASS, values_match=False, all_bound=False, refused=True
    )


@pytest.mark.parametrize(
    "slot,original,wrong",
    [
        ("approval", "禁止", "允许"),
        ("approval", "允许", "禁止"),
        ("reading", "峰值 19，均值 14", "19"),
        ("reading", "峰值 19，均值 14", "14"),
    ],
)
def test_no_polarity_inference_or_substring_extraction(slot, original, wrong):
    rows = [_row("a", slot, original)]
    assert _check(rows, routes=[[slot]], claims={slot: original}) == _PASS
    assert _check(rows, routes=[[slot]], claims={slot: wrong}) == dict(
        _PASS, values_match=False, all_bound=False, refused=True
    )


def test_same_value_in_wrong_slot_and_missing_or_invisible_source():
    assert _check([_row("a", slot="limit")]) == dict(_DENY, admissible=True)
    assert _check([_row("a")], visible=[]) == _check([]) == _DENY
    for cited in ([], ["unknown"], ["a", "unknown"]):
        assert _check([_row("a")], cited=cited) == dict(_DENY, ready=True)


@pytest.mark.parametrize("state", ["issued", "revoked"])
def test_hidden_successor_blocks_the_previous_version_at_effective_time(state):
    records = [_row("a"), _row("b", value="7 kg", version=2, effective=5, state=state)]
    assert _check(records, as_of=4) == _PASS
    assert _check(records) == _DENY
    selected = dict(visible=["b"], cited=["b"], claims={"mass": "7 kg"})
    assert _check(records, **selected) == (_PASS if state == "issued" else _DENY)
    assert _check(records, visible=["b"], cited=["b"])["refused"]


@pytest.mark.parametrize("state", ["issued", "revoked"])
def test_same_version_conflict_or_withdrawal_defeats_visible_copy_in_either_order(state):
    rows = [_row("old"), _row("a", version=2), _row("b", value="7 kg", version=2, state=state)]
    for records in (rows, rows[::-1]):
        assert _check(records) == _DENY
        assert _check(records, visible=["old"], cited=["old"]) == _DENY
        assert _check([*records, _row("new", version=3)], visible=["new"], cited=["new"]) == _PASS


def test_correct_values_do_not_excuse_redundant_citations():
    rows = [_row("a"), _row("copy")]
    both = ["a", "copy"]
    assert _check(rows, visible=both, cited=both) == dict(
        _PASS, minimal=False, all_bound=False, refused=True
    )
    assert _check(rows, visible=both, cited=["copy"]) == _PASS


def test_multiple_candidate_values_must_bind_by_slot_and_polarity():
    rows = [_row("a", "start", "17"), _row("b", "end", "23")]
    request = dict(routes=[["start", "end"]], visible=["b", "a"], cited=["a", "b"])
    exact = {"start": "17", "end": "23"}
    assert _check(rows, **request, claims=exact) == _PASS
    for claims in ({"start": "23", "end": "17"}, {"start": "17"}, {"start": "17", "end": "17"}):
        result = _check(rows, **request, claims=claims)
        assert result["minimal"] and not result["values_match"] and result["refused"]
    assert _check(rows[:1], **request, claims=exact) == _DENY
    request["cited"] = ["a"]
    assert _check(rows, **request, claims=exact) == dict(_DENY, ready=True, admissible=True)


def test_a_plan_is_not_execution_and_an_independent_receipt_can_suffice():
    rows = [_row("a", "plan", "send"), _row("b", "execution", "sent", state="draft")]
    options = dict(routes=[["approval", "execution"], ["receipt"]], visible=["a", "b", "c"])
    assert _check(rows, **options, claims={"plan": "send"})["refused"]
    assert _check(rows, **options, cited=["b"], claims={"execution": "sent"}) == _DENY
    rows.extend([_row("r", "approval", "yes", state="revoked"), _row("c", "receipt", "sent")])
    assert _check(rows, **options, cited=["c"], claims={"receipt": "sent"}) == _PASS


@pytest.mark.parametrize(
    "changes", [dict(visible=["a", "a"]), dict(cited=["a", "a"]), dict(routes=[]), dict(as_of=True)]
)
def test_invalid_envelopes_fail_closed_without_payload(changes):
    assert _check([_row("a")], **changes) == _DENY
    assert _check([_row("a", state="unknown")]) == _DENY
