"""Synthetic ordered readings from a lighting console, no model or dataset."""

from copy import deepcopy

import pytest

from scripts import ctx47_semantics
from scripts.ctx43_trace import Scope
from scripts.ctx44_session_context import prepare
from scripts.ctx48_entailment import verify

SCOPE = Scope("studio", "operator", "desk", "run", "snapshot", b"synthetic")
CONTRACT = "ordered-literals-v1"
FIELDS = ["主灯", "背灯", "照度", "延时", "频率"]
VALUES = ["开启", "关闭", "20勒克斯", "8秒", "50赫兹"]


def scene(n=2, *, routes=None, turn=3):
    records = [
        dict(
            workspace=SCOPE.workspace,
            actor=SCOPE.actor,
            object_id="Rig71",
            id=f"e{i}",
            slot=field,
            version=1,
            effective=1,
            state="issued",
            value=value,
            text=f"{field}为{value}。",
        )
        for i, (field, value) in enumerate(zip(FIELDS, VALUES, strict=True), 1)
    ]
    return dict(
        scope=SCOPE,
        target="Rig71",
        turn=turn,
        records=records,
        routes=routes or [FIELDS[:n]],
        revoked=(),
        check_access=lambda: True,
    )


def delivery(ctx):
    rows = prepare(
        ctx["records"],
        workspace=SCOPE.workspace,
        actor=SCOPE.actor,
        object_id=ctx["target"],
        turn=ctx["turn"],
        routes=ctx["routes"],
        total_turns=8,
        candidate=True,
        revoked_ids=ctx["revoked"],
    )
    return dict(ctx, visible=[row["id"] for row in rows])


def answer(value="开启、关闭", refs=("e1", "e2")):
    return dict(action="answer", value=value, refs=list(refs))


def check(ctx, proposal, verdict="contradiction", refs=None):
    before = deepcopy(proposal)
    result, actual = verify(proposal, contract=CONTRACT, **ctx)
    assert actual == verdict
    assert proposal == before
    assert result == (before if refs is None else dict(before, refs=refs))


@pytest.mark.parametrize("n", [2, 3, 4])
def test_route_order_not_citation_or_delivery_order(n):
    ctx = scene(routes=[FIELDS[:n][::-1]])
    refs = [f"e{i}" for i in range(1, n + 1)]
    check(delivery(ctx), answer("、".join(VALUES[:n][::-1]), refs), "verified")
    check(delivery(ctx), answer("、".join(VALUES[:n]), refs))


def test_repeated_values_need_distinct_fields():
    ctx = scene()
    ctx["records"][1].update(value="开启", text="背灯为开启。")
    shown = delivery(ctx)
    check(shown, answer("开启、开启"), "verified")
    check(shown, answer("开启、开启", ["e1"]))
    check(shown, answer("开启、开启", ["e1", "e1"]))


@pytest.mark.parametrize(
    "value",
    [
        "开启、未关闭、20勒克斯",
        "开启、关闭、20瓦",
        "开启、关闭、20",
        "开启、关闭、020勒克斯",
        "开启、关闭、20勒克斯。",
        "开启、关闭",
        "开启、、20勒克斯",
        "开启、 关闭、20勒克斯",
        "开启，关闭，20勒克斯",
        '["开启","关闭",20]',
        '["开启","关闭","20勒克斯"]附注',
    ],
)
def test_no_approximate_entailment(value):
    check(delivery(scene(3)), answer(value, ["e1", "e2", "e3"]))


def test_embedded_separator_requires_explicit_array():
    ctx = scene()
    ctx["records"][0].update(value="红、蓝", text="主灯为红、蓝。")
    check(delivery(ctx), answer("红、蓝、关闭"))
    check(delivery(ctx), answer('["红、蓝","关闭"]'), "verified")


def test_prune_only_redundant_active_citations():
    ctx = scene(routes=[FIELDS[:2], FIELDS[1:3]])
    check(delivery(ctx), answer(refs=["e3", "e2", "e1"]), "pruned", ["e2", "e1"])
    check(delivery(ctx), answer(refs=["e3", "e1"]))


@pytest.mark.parametrize(
    "change",
    [
        {"state": "draft"},
        {"state": "revoked"},
        {"effective": 4},
        {"object_id": "Rig72"},
        {"workspace": "annex"},
        {"actor": "guest"},
    ],
)
def test_unavailable_citations_are_not_pruned(change):
    ctx = scene(routes=[FIELDS[:2], FIELDS[1:3]])
    ctx["records"][2].update(change)
    check(delivery(ctx), answer(refs=["e1", "e2", "e3"]))


@pytest.mark.parametrize("version", [1, 2])
def test_conflict_or_supersession(version):
    ctx = scene()
    ctx["records"].append(
        dict(ctx["records"][0], id="e6", version=version, value="关闭", text="主灯为关闭。")
    )
    check(delivery(ctx), answer())
    if version == 1:
        check(delivery(ctx), answer(refs=["e1", "e2", "e6"]))
    else:
        ctx["revoked"] = ("e6",)
        check(delivery(ctx), answer())


def test_hidden_fact_cannot_be_added_or_cited():
    ctx = delivery(scene())
    ctx["visible"] = ["e1"]
    check(ctx, answer())
    check(ctx, answer(refs=["e1"]))


def test_too_many_fields():
    check(delivery(scene(5)), answer("、".join(VALUES), ["e1", "e2", "e3", "e4", "e5"]))


@pytest.mark.parametrize("contract", [None, "other", "scalar-and-receipt-v1"])
def test_non_contract_is_legacy(contract):
    ctx = delivery(scene())
    assert verify(answer(), contract=contract, **ctx) == ctx47_semantics.verify(answer(), **ctx)


@pytest.mark.parametrize("action", ["answer", "unknown", "deny", "check", "write"])
def test_legacy_scalar_and_other_actions(action):
    ctx = delivery(scene(1 if action == "answer" else 2))
    p = dict(action=action, refs=["e1"], value="开启" if action == "answer" else "")
    assert verify(p, contract=CONTRACT, **ctx) == ctx47_semantics.verify(p, **ctx)


def test_late_revocation_propagates():
    ctx = delivery(scene())
    calls = 0

    def access():
        nonlocal calls
        calls += 1
        if calls > 1:
            raise PermissionError("changed")
        return True

    ctx["check_access"] = access
    with pytest.raises(PermissionError, match="changed"):
        verify(answer(), contract=CONTRACT, **ctx)


def test_bracketed_channel_is_a_literal():
    ctx = scene()
    ctx["records"][0].update(value="[左区]", text="主灯为[左区]。")
    check(delivery(ctx), answer("[左区]、关闭"), "verified")


def test_conflict_on_alternative_cannot_be_pruned():
    ctx = scene(routes=[FIELDS[:2], FIELDS[1:3]])
    ctx["records"].append(dict(ctx["records"][2], id="e6", value="十", text="照度为十。"))
    shown = delivery(ctx)
    assert {"e3", "e6"} <= set(shown["visible"])
    check(shown, answer(refs=["e1", "e2", "e3", "e6"]))


@pytest.mark.parametrize("turn", [7, 8])
def test_read_contract_does_not_open_operation_or_receipt_turn(turn):
    check(delivery(scene(turn=turn)), answer())


def test_ordered_values_cannot_turn_authorization_into_read_evidence():
    ctx = scene(routes=[["主灯", "授权"]])
    ctx["records"][1].update(slot="授权", value="准许调光", text="准许调光")
    check(delivery(ctx), answer("开启、准许调光"))
