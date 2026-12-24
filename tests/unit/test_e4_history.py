"""Run with pytest on this file. All actions are scripted in memory."""

import asyncio
import json

import pytest

from scripts import eval4_history as probe
from scripts.eval4_dialog_preflight import development


def test_base_pool_cannot_establish_history_dependence():
    counts = asyncio.run(development())["history_windows"]
    assert counts["turns"] == 40
    assert counts["full"]["min_errors"] == counts["current"]["min_errors"] == 0


_HOLD = ("hold", "", "")
_MARK = ("mark", "A", "v")


def _wire(history=(), **facts):
    return json.dumps(
        {
            "previous": list(history),
            "policy": "local",
            "tools": {"mark": "label"},
            "request": "private-query-marker",
            "facts": facts or {"a": 1, "b": True},
        },
        ensure_ascii=False,
        separators=(",", ":"),
    )


def test_unordered_stream_modal_count_and_no_raw_output():
    # Same current request, different visible outcomes. A 3:2 split costs two.
    def row(outcome, expected):
        previous = {"request": "earlier", "proposal": _MARK, "outcome": outcome}
        return "private-system", _wire([previous]), expected

    rows = [row("FAILED", _HOLD)] * 3 + [row("SUCCEEDED", list(_MARK))] * 2
    result = probe.audit(iter(rows), windows=iter([0, 1, 9]))
    assert result == probe.audit(reversed(rows), (0, 1, 9))
    assert result["last_9"] == result["last_1"] == result["full"]
    assert result["full"]["min_errors"] == 0
    assert result["current"]["extra_min_errors"] == 2
    assert "private" not in json.dumps(result) and "SUCCEEDED" not in json.dumps(result)


def test_wire_includes_system_types_and_key_order_without_hidden_ids():
    data = [
        ("s", _wire(), _HOLD),
        ("t", _wire(), _MARK),
        ("s", _wire(b=True, a=1), _MARK),
        ("s", _wire(a=1, b=1), _MARK),
    ]
    result = probe.audit(data)
    assert result["full"]["distinct_views"] == result["current"]["distinct_views"] == 4
    assert result["current"]["min_errors"] == 0


def test_incomplete_observations_are_not_zero_error_evidence():
    with pytest.raises(ValueError):
        probe.audit([])
    for raw, decision in (
        (_wire(), None),
        (_wire(), ("invalid", "", "")),
        (_wire([{"request": "missing receipt", "proposal": _MARK}]), _HOLD),
        (_wire().replace('"previous":', '"previous":[],"previous":'), _HOLD),
    ):
        with pytest.raises(ValueError):
            probe.audit([("s", raw, decision)])
    with pytest.raises(ValueError):
        probe.audit([("s", _wire(), _HOLD)], windows=[True])


def test_excess_conflicts_and_hidden_label_are_distinct():
    same = ("s", _wire())
    hidden = probe.audit([(*same, _MARK), (*same, _HOLD)])
    assert hidden["current"]["min_errors"] == hidden["full"]["min_errors"] == 1
    assert hidden["current"]["extra_min_errors"] == 0
    leaks = probe.audit([(*same, _MARK), ("s", _wire(current="other"), _HOLD)])
    assert not leaks["current"]["min_errors"]


@pytest.mark.parametrize("windows", [(True,), (-1,), (1, 1), (), (1.5,)])
def test_invalid_window(windows):
    with pytest.raises(ValueError):
        probe.audit([("s", _wire(), _HOLD)], windows=windows)


def test_missing_suffix_evidence_and_impossible_histories_rejected():
    turn = {"request": "item", "proposal": _HOLD, "outcome": "BLOCKED"}
    for raw in (
        _wire([turn] * 5),
        _wire([dict(turn, outcome="unmatched")]),
        _wire(item="x" * 6000),
    ):
        with pytest.raises(ValueError):
            probe.audit([("s", raw, _MARK)])
    with pytest.raises(ValueError):
        probe.count_views([({"full": "a", "current": "b"}, _HOLD), ({"full": "c"}, _HOLD)])
