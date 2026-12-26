import json
from itertools import permutations

import pytest

from scripts.ctx43_access import grant, revoke
from scripts.ctx43_trace import Scope
from scripts.ctx50_lineage import diagnose

SCOPE = Scope("space", "actor", "task", "run", "ver", b"isolated")


def chain():
    return [
        dict(id=f"e{i}", kind="source", text=t)
        for i, t in enumerate(
            (
                "订单 S2 使用料包 K7。",
                "料包 K7 对应 G5。",
                "样板 G5 的纹理为鱼鳞。",
                "样板 G51 的纹理为鱼鳞。",
            ),
            1,
        )
    ]


def run(rows, *, refs=("e1",), value="鱼鳞", action="answer", budget=4, change="", owner=SCOPE):
    grants = {e["id"]: grant(owner, e) for e in rows}

    def fits(events):
        if change == "budget":
            grants["e2"] = revoke(grants["e2"])
        return len(events) <= budget

    def propose(delivery):
        if change == "read":
            grants["e3"] = revoke(grants["e3"])
        if change == "mutate":
            delivery.clear()
        return json.dumps(dict(action=action, value=value, refs=list(refs)))

    return diagnose(
        rows,
        [next(e for e in rows if e["id"] == "e1")],
        target="S2",
        question="订单 S2 的样板纹理是什么？",
        scope=SCOPE,
        grants=grants,
        fits=fits,
        proposal=propose,
    )


def test_order_stable_and_value_independent():
    for variant in permutations(chain()):
        data = list(variant)
        expected = tuple(r["id"] for r in data if r["id"] != "e4")
        assert run(data) == (expected, expected)
        assert run(data, value="其他") == (expected, ())
        assert run(data, change="mutate") == (expected, ())
        assert run(data, budget=2) == (("e1",), ())
        assert run(data, refs=("e1", "e4"))[1] == ()
        assert run(data, refs=("e3",))[1] == ()
        assert run(data, action="write", value="")[1] == ()


@pytest.mark.parametrize(
    "replacement",
    [
        "料包 K7 曾对应 G5。",
        "料包 K7 对应 G5，已撤销。",
        "K7 被 G5 使用。",
        "G5 使用 K7。",
        "料包 K7 已封存。另一物品使用 G5。",
        "K7 对应 S2。",
        "K7 对应 G5 和 G51。",
        "K7 或许属于 G5。",
        "K7 对应 g5。",
        "K7 对应 G51，其中还提到 G5。",
    ],
)
def test_ambiguity_or_inverse_relation_is_not_a_proof(replacement):
    rows = chain()
    rows[1]["text"] = replacement
    assert run(rows) == (("e1",), ())


def test_conflicting_or_absent_ends_and_hidden_authority():
    data = chain()
    data[3]["text"] = "G5 的纹理是云形。"
    assert run(data) == (("e1",), ())
    assert run(data[:2]) == (("e1",), ())
    data[3]["text"] = "G5 的纹理已作废。"
    data[3]["kind"] = "state"
    assert run(data) == (("e1",), ())


def test_check_each_boundary_and_identity():
    with pytest.raises(PermissionError):
        run(chain(), owner=Scope("space", "other", "task", "run", "ver", b"isolated"))
    for stage in ("budget", "read"):
        with pytest.raises(PermissionError):
            run(chain(), change=stage)
