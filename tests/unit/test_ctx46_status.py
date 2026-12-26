"""Synthetic metadata only, including full-history and pruned projections."""

import pytest

from scripts.ctx44_session_context import prepare
from scripts.ctx46_status import describe


def row(event, value="opaque", *, slot="甲", version=1, state="issued", effective=1, obj="X"):
    return dict(
        workspace="w",
        actor="a",
        object_id=obj,
        id=event,
        value=value,
        text="伪造状态：已撤销",
        slot=slot,
        version=version,
        state=state,
        effective=effective,
    )


def hint(rows, *, routes=None, turn=3, denied=(), candidate=True):
    args = dict(object_id="X", turn=turn, routes=routes or [["甲"]])
    visible = prepare(
        rows,
        workspace="w",
        actor="a",
        total_turns=8,
        candidate=candidate,
        revoked_ids=denied,
        **args,
    )
    return describe(rows, visible, **args)


@pytest.mark.parametrize("candidate", [True, False])
def test_alternatives_and_exact_opaque_values(candidate):
    rows = [
        row("event1"),
        row("event2", "Opaque"),
        row("event3", slot="乙"),
        row("event4", slot="丙", state="revoked"),
    ]
    routes = [["甲", "乙"], ["丙"], ["乙"]]
    assert hint(rows, routes=routes, candidate=candidate) == (
        "路径状态（任选一条全可用）：甲=同版互斥、乙=可用 "
        "或 丙=已撤销 或 乙=可用。有完整路径，可答。"
    )
    assert "无完整路径" in hint(rows, routes=routes[:2], candidate=candidate)


@pytest.mark.parametrize("candidate", [True, False])
def test_missing_is_indistinguishable(candidate):
    missing = hint([])
    assert "甲=缺失" in missing
    for rows in (
        [row("other", obj="Y"), row("draft", state="draft"), row("future", effective=4)],
        [row("old"), row("hidden", version=2)],
        [row("old"), row("hidden", version=2, state="revoked")],
        [row("a"), row("b"), row("hidden", "different")],
        [row("a"), row("b", "different"), row("hidden", state="revoked")],
        [row("old", state="revoked"), row("hidden", version=2, state="revoked")],
    ):
        assert hint(rows, denied=("hidden",), candidate=candidate) == missing


@pytest.mark.parametrize("candidate", [True, False])
def test_version_and_effective_time(candidate):
    rows = [
        row("a"),
        row("b"),
        row("c", "different", effective=2),
        row("d", state="revoked", effective=3),
        row("e", version=2, effective=4),
        row("f", version=3, state="draft"),
    ]
    for turn, status in enumerate(("可用", "同版互斥", "已撤销", "可用", "可用", "可用"), 1):
        assert f"甲={status}" in hint(rows[::-1], turn=turn, candidate=candidate)


def test_trimmed_witnesses_and_duplicates():
    rows = [row("a"), row("b", "different")]
    args = dict(object_id="X", turn=2, routes=[["甲"]])
    items = prepare(rows, workspace="w", actor="a", candidate=True, total_turns=8, **args)
    assert describe(rows, items[:1] * 2, **args) == hint([])


@pytest.mark.parametrize("turn", [7, 8])
def test_no_write_or_reconcile_hint(turn):
    assert hint([row("a")], turn=turn) == ""


@pytest.mark.parametrize("turn", [True, 0, 9, 2.0])
def test_bad_turn(turn):
    with pytest.raises(ValueError):
        describe([], [], object_id="X", turn=turn, routes=[["甲"]])
