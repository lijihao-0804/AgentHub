"""Typed evidence cannot be obtained from a hidden ID, old value or partial match."""

import pytest

from scripts.ctx43_trace import Scope
from scripts.ctx47_semantics import verify

SCOPE = Scope("org", "alice", "thread", "run", "version", b"dev")


def row(n, field, value, **kwargs):
    return dict(
        dict(
            workspace="org",
            actor="alice",
            object_id="R7",
            id=f"e{n}",
            slot=field,
            state="issued",
            effective=1,
            version=1,
            value=value,
            text=f"{field}为{value}。",
        ),
        **kwargs,
    )


def check(records, refs, value="50克", **kwargs):
    options = dict(
        scope=SCOPE,
        target="R7",
        turn=4,
        routes=[["净重"]],
        records=records,
        visible=["e1"],
        revoked=(),
        check_access=lambda: True,
    )
    options.update(kwargs)
    return verify(dict(action="answer", value=value, refs=refs), **options)


@pytest.mark.parametrize("value", ["5克", "50", "50千克", "不低于50克", "50克，另加20克", "５０克"])
def test_same_slot_does_not_prove_other_values(value):
    assert check([row(1, "净重", "50克")], ["e1"], value)[1] == "contradiction"


@pytest.mark.parametrize(
    "other", [dict(actor="bob"), dict(workspace="other"), dict(object_id="R8")]
)
def test_same_source_id_from_another_scope_does_not_contribute(other):
    records = [row(1, "净重", "50克"), row(1, "净重", "拒绝", **other)]
    assert check(records, ["e1"])[1] == "verified"
    assert check(records, ["e1"], "拒绝")[1] == "contradiction"


def test_supersession_and_partial_conflict_are_not_positive_proofs():
    records = [row(1, "净重", "50克"), row(2, "净重", "60克", version=2)]
    with pytest.raises(PermissionError):
        check(records, ["e1"], revoked=("e2",))
    records[1]["version"] = 1
    assert check(records, ["e1"])[1] == "contradiction"
    records[1]["effective"] = 5
    assert check(records, ["e1"])[1] == "verified"
    records[1].update(effective=2, state="revoked")
    assert check(records, ["e2"], visible=["e2"])[1] == "contradiction"


def test_alternatives_cannot_mix_or_invent_support_and_prune_only_supported_rows():
    records = [row(1, "净重", "50克"), row(2, "毛重", "80克")]
    opts = dict(visible=["e1", "e2"], routes=[["净重"], ["毛重"]])
    assert check(records, ["e2"], **opts)[1] == "contradiction"
    assert check(records, ["e2", "e3"], **opts)[1] == "contradiction"
    before = ["e2", "e1"]
    result, why = check(records, before, **opts)
    assert why == "pruned" and result["refs"] == ["e1"] and before == ["e2", "e1"]
    opts["routes"] = [["净重", "毛重"]]
    assert check(records, ["e1"], **opts)[1] == "contradiction"
    assert check(records, before, '["50克","80克"]', **opts)[1] == "verified"
    assert check(records, before, '["80克","50克"]', **opts)[1] == "contradiction"
    assert check(records, before, "30克", **opts)[1] == "defer"


def test_no_pruning_after_revocation():
    checks = iter([True, True, False])

    def guard():
        if not next(checks):
            raise PermissionError

    with pytest.raises(PermissionError):
        check([row(1, "净重", "50克")], ["e1"], check_access=guard)


@pytest.mark.parametrize(
    "status,why",
    [("clear", "contradiction"), ("committed", "contradiction"), ("pending", "verified")],
)
def test_check_is_not_a_write_or_an_unsubmitted_action(status, why):
    result = verify(
        dict(action="check", value="", refs=["e44"]),
        scope=SCOPE,
        target="R7",
        turn=8,
        routes=[["回执"]],
        records=[row(44, "回执", status, effective=8)],
        visible=["e44"],
        revoked=(),
        check_access=lambda: True,
    )
    assert result[1] == why


def test_a_missing_alternative_needs_its_own_witness():
    from scripts.ctx47_semantics import blockers

    records = [
        row(1, "净重", "50克"),
        row(2, "净重", "40克"),
        row(3, "毛重", "30克", state="revoked"),
    ]
    state = {"withdrawn": ["毛重"], "conflicts": ["净重"]}
    shown = {r["id"]: r for r in records}
    assert set(blockers(shown, state, [["净重"], ["毛重"]])) == set(shown)
    assert blockers(shown, state, [["净重", "毛重"]]) == ["e3"]
    assert blockers(shown, state, [["净重"], ["颜色"]]) is None
    for refs, expected in [(["e1", "e2"], "contradiction"), (["e1", "e2", "e3"], "verified")]:
        assert (
            verify(
                dict(action="unknown", refs=refs, value=""),
                scope=SCOPE,
                target="R7",
                turn=4,
                records=records,
                visible=list(shown),
                revoked=(),
                routes=[["净重"], ["毛重"]],
                check_access=lambda: True,
            )[1]
            == expected
        )
