"""Cutting one witness must not become a reason to refuse."""

from copy import deepcopy
from unittest.mock import Mock

import pytest

from scripts.ctx44_session_context import prepare
from scripts.ctx46_conflict_control import decide, propose
from scripts.ctx46_temporal_probes import cases


def _snapshot(row):
    scope = {
        k: row[k]
        for k in ("workspace", "actor", "object_id", "turn", "routes", "records", "revoked_ids")
    }
    delivered = prepare(candidate=True, **scope)
    arrivals = {r["id"]: row["arrivals"].get(r["id"], 1) for r in row["records"]}
    slots = frozenset(s for path in row["routes"] for s in path)
    return dict(
        contract="closed-single-value-read",
        delivered=delivered,
        fact_slots=slots,
        arrivals=arrivals,
        total_turns=8,
        **scope,
    )


def test_all_temporal_controls_and_no_gate_bypass():
    delegate = Mock(return_value={"action": "delegate"})
    items = cases()
    for item in items:
        snapshot = _snapshot(item)
        result = decide(still_authorized=lambda: True, delegate=delegate, **snapshot)
        if item["proof"]:
            assert result["action"] == "unknown" and result["value"] == ""
            assert set(result["refs"]) == set(item["proof"])
            assert len(result["refs"]) == len(item["proof"])
            for key in result["refs"]:
                cut = [r for r in snapshot["delivered"] if r["id"] != key]
                assert propose(**{**snapshot, "delivered": cut}) is None
        else:
            assert result == {"action": "delegate"}
    assert delegate.call_count == 780


def _proof():
    return _snapshot(next(x for x in cases() if x["proof"] and len(x["routes"]) == 1))


def test_shared_conflict_is_sufficient_even_with_longer_alternatives():
    snap = _proof()
    a, b = propose(**snap)["refs"]
    pair = [row for row in snap["records"] if row["id"] in (a, b)]
    shared = pair[0]["slot"]
    for n, slot in enumerate(("其它必要条件", "补充要求")):
        snap["records"] += [
            {**r, "id": f"e{800 + n * 2 + i}", "slot": slot} for i, r in enumerate(pair)
        ]
    snap["routes"] = [[shared, "其它必要条件"], ["补充要求", shared]]
    result = propose(**_snapshot(snap))
    assert set(result["refs"]) == {a, b}


def test_scope_binding_and_integrity():
    snap = _proof()
    original = propose(**snap)
    for field in ("workspace", "actor", "object_id"):
        other = [{**r, field: "foreign", "value": "hidden"} for r in snap["records"]]
        assert propose(**{**snap, "records": other + snap["records"]}) == original
    stale = deepcopy(snap)
    stale["delivered"][0]["text"] = "not sent"
    with pytest.raises(ValueError, match="Unbound"):
        propose(**stale)
    with pytest.raises(ValueError):
        propose(**{**snap, "delivered": snap["delivered"][::-1]})


def test_effectful_and_open_requests_are_out_of_scope():
    snap = _proof()
    for kind in ("write", "check", "free text", "", None, True):
        assert propose(**{**snap, "contract": kind}) is None
    assert propose(**{**snap, "turn": 7}) is None
    for slot in ("授权", "回执", "审批"):
        revised = {**snap, "routes": [[*snap["routes"][0], slot]]}
        assert propose(**_snapshot(revised)) is None


def test_revocation_aborts_even_if_it_arrives_during_delegate():
    snap = _proof()
    delegate = Mock(return_value={"action": "answer"})
    for grant in [[False], [1], [True, False]]:
        with pytest.raises(PermissionError):
            decide(still_authorized=Mock(side_effect=grant), delegate=delegate, **snap)
        delegate.assert_not_called()
    with pytest.raises(PermissionError):
        decide(
            still_authorized=Mock(side_effect=[True, True, False]),
            delegate=delegate,
            **{**snap, "delivered": []},
        )
    delegate.assert_called_once_with()


def test_future_arrivals_and_non_read_scopes():
    snap = _proof()
    assert propose(**{**snap, "fact_slots": frozenset()}) is None
    delegate = Mock()
    for extra in ({"total_turns": 6, "turn": 5}, {"turn": 7}, {"contract": "check"}):
        with pytest.raises(ValueError):
            decide(still_authorized=lambda: True, delegate=delegate, **{**snap, **extra})
    delegate.assert_not_called()
    snap["arrivals"][propose(**snap)["refs"][0]] = snap["turn"] + 1
    with pytest.raises(ValueError, match="history prefix"):
        propose(**snap)


def test_bound_work_without_guessing():
    snap = _proof()
    a, b = propose(**snap)["refs"]
    pair = [row for row in snap["records"] if row["id"] in (a, b)]
    snap["records"] = [
        {**r, "slot": f"x{n}", "id": f"e{300 + n * 2 + i}"}
        for n in range(13)
        for i, r in enumerate(pair)
    ]
    snap["routes"] = [[f"x{n}"] for n in range(13)]
    assert propose(**_snapshot(snap)) is None
