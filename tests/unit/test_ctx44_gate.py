from copy import deepcopy

import pytest

from packages.agent_runtime.context.evidence_gate import decide
from packages.agent_runtime.context.evidence_requirements import assess
from scripts.ctx44_sufficiency import assess as legacy_assess

_SCOPE = {"workspace": "space", "actor": "reader", "object_id": "item"}
_ROUTES = [["origin", "review"], ["receipt"]]


def _record(event, slot="receipt", **changes):
    return {
        **_SCOPE,
        "id": event,
        "slot": slot,
        "version": 1,
        "effective": 2,
        "state": "issued",
        "value": "confirmed",
        **changes,
    }


def _gate(records, visible, cited=None, **changes):
    options = {**_SCOPE, "as_of": 5, "routes": _ROUTES, **changes}
    return decide(records, visible=visible, cited=cited, **options)


def test_compatibility_and_optional_attachment():
    assert legacy_assess is assess
    records = [_record("a", "origin"), _record("b", "review")]
    before = deepcopy(records)
    result = _gate(records, ["b", "a"], ["a", "b"])
    assert result == {"ready": True, "eligible": ["a", "b"], "accepted": True}
    assert records == before
    records.append(_record("c", "attachment"))
    assert _gate(records, ["a", "b", "c"], ["b", "a"])["accepted"]
    assert not _gate(records, ["a", "b", "c"], ["b", "a", "c"])["accepted"]


@pytest.mark.parametrize("cited", [None, [], ["a"], ["a", "b"], ["b", "hidden"], ["unknown"]])
def test_ready_does_not_imply_accepted(cited):
    records = [_record("a", "origin"), _record("b"), _record("hidden", "review")]
    result = _gate(records, ["a", "b"], cited)
    assert result == {"ready": True, "eligible": ["a", "b"], "accepted": False}
    assert _gate(records, ["a", "b"], ["b"])["accepted"]


@pytest.mark.parametrize("field", list(_SCOPE))
def test_other_scopes_are_indistinguishable_from_absence(field):
    local = [_record("local", "origin")]
    other = _record("outside", "review", **{field: "elsewhere"})
    withdrawal = _record("foreign", "origin", version=2, state="revoked", **{field: "elsewhere"})
    args = (["local", "outside", "foreign"], ["local", "outside"])
    assert (
        _gate(local + [other, withdrawal], *args)
        == _gate(local, *args)
        == {
            "ready": False,
            "eligible": ["local"],
            "accepted": False,
        }
    )


@pytest.mark.parametrize("state", ["issued", "revoked"])
def test_resolve_before_visibility(state):
    records = [_record("old"), _record("new", version=2, effective=5, state=state)]
    assert _gate(records, ["old"], ["old"], as_of=4)["accepted"]
    assert _gate(records, ["old"], ["old"]) == {
        "ready": False,
        "eligible": [],
        "accepted": False,
    }
    assert _gate(records, ["old", "new"], ["new"])["accepted"] is (state == "issued")


def test_draft_future_and_conflict_do_not_supply_slots():
    records = [
        _record("a"),
        _record("b", value="different"),
        _record("c", "origin", state="draft"),
        _record("d", "review", effective=6),
    ]
    assert _gate(records, ["a", "c", "d"], ["a"]) == {
        "ready": False,
        "eligible": [],
        "accepted": False,
    }


def test_unrelated_withdrawal_does_not_veto_alternative():
    records = [_record("a", "origin", state="revoked"), _record("b")]
    assert _gate(records, ["a", "b"], ["b"]) == {
        "ready": True,
        "eligible": ["b"],
        "accepted": True,
    }


@pytest.mark.parametrize(
    "changes",
    [
        {"version": True},
        {"effective": -1},
        {"value": ""},
        {"state": "unknown"},
    ],
)
def test_reject_bad_record(changes):
    with pytest.raises(ValueError):
        _gate([_record("a", **changes)], ["a"], ["a"])


def test_reject_ambiguous_identity_and_bad_visibility():
    with pytest.raises(ValueError):
        _gate([_record("a"), _record("a", "review")], ["a"], ["a"])
    for visible in ("a", ["a", "a"], [False], [None]):
        with pytest.raises(ValueError):
            _gate([_record("a")], visible, ["a"])


@pytest.mark.parametrize("field", list(_SCOPE))
def test_reused_id_in_other_scope_cannot_supply_or_replace_local_slot(field):
    own = _record("same", "origin")
    foreign = _record("same", **{field: "elsewhere"})
    for records in ([own, foreign], [foreign, own]):
        assert _gate(records, ["same"], ["same"]) == {
            "ready": False,
            "eligible": ["same"],
            "accepted": False,
        }
        assert _gate(records, ["same"], ["same"], routes=[["origin"]])["accepted"]


def test_equal_winners_are_alternatives_not_jointly_minimal():
    records = [_record("a"), _record("b")]
    assert _gate(records, ["a", "b"], ["b"])["accepted"]
    assert not _gate(records, ["a", "b"], ["a", "b"])["accepted"]
    assert not _gate(records, [], ["a"])["ready"]
    with pytest.raises(ValueError):
        _gate(records, ["a"], ["a", "a"])
