"""Synthetic DEV views only."""

from copy import deepcopy

import pytest

from packages.agent_runtime.context.evidence_focus import choose
from scripts.ctx47_closure import select


def view(*texts):
    return [dict(id=f"e{i}", kind="source", text=s) for i, s in enumerate(texts)]


def run(rows, limit=5, **kwargs):
    before = deepcopy(rows)
    opts = dict(target="D42", question="D42", fits=lambda r: len(r) <= limit)
    opts.update(kwargs)
    base = choose(rows, **opts)
    result = select(rows, **opts)
    assert rows == before
    assert opts["fits"](result)
    assert len(base) <= len(result) <= len(base) + 3
    assert [r for r in result if r in base] == base
    assert [r for r in rows if r in result] == result
    return [r["id"] for r in result if r not in base]


def test_name_bridge_in_reverse_order():
    rows = view("云庭对应白石。", "D42别名为云庭。", "云庭景色。", "云庭墙面。", "结束。")
    assert run(rows, 3) == ["e0"]


def test_no_recency_or_background_expansion():
    rows = view("昨天。", "布景。", "D42布景。", "布景。", "结束。")
    assert run(rows, 3) == []


def test_foreign_code_and_prefix():
    rows = view("D42别名为云庭。", "D420云庭对应白石。", "X7云庭对应山谷。")
    assert run(rows) == []


def test_protected_not_a_root():
    rows = view("X1别名为云庭。", "云庭对应白石。", "云庭壁。", "云庭楼。", "结束。")
    rows[0]["kind"] = "policy"
    assert run(rows, 3) == []


@pytest.mark.parametrize("kind", ["user", "state", "policy"])
def test_protected_budget(kind):
    rows = view("D42别名为云庭。", "云庭对应白石。", "尾。")
    rows[0]["kind"] = kind
    assert run(rows, 1) == []
    with pytest.raises(ValueError):
        select(rows, target="D42", question="D42", fits=lambda r: False)


def test_ambiguous_ids():
    rows = view("D42", "其他")
    rows[1]["id"] = rows[0]["id"]
    with pytest.raises(ValueError):
        select(rows, target="D42", question="D42", fits=lambda r: True)


def test_name_in_background_is_not_a_lookup():
    rows = view("云庭壁画。", "D42别名为云庭。", "云庭景色。", "云庭墙面。", "结束。")
    assert run(rows, 4) == []


def test_three_additions_and_fresh_grant():
    rows = view(
        "D42别名为云庭。",
        "云庭对应石塔。",
        "云庭对应北塔。",
        "云庭对应东塔。",
        "云庭对应南塔。",
        "云庭对应西塔。",
        "尾。",
    )
    assert len(run(rows, 6)) == 3
    assert len(run(rows, 4)) == 2
    assert run(rows[1:], 4) == []


def test_reject_large_link_and_try_shorter():
    rows = view(
        "D42别名为云庭。",
        "云庭对应石塔。",
        "云庭对应北塔。",
        "云庭对应东塔。",
        "云庭对应南塔。",
        "云庭对应西塔。",
        "尾。",
    )
    assert run(
        rows, fits=lambda r: len(r) <= 3 and not any(e["text"] == "云庭对应石塔。" for e in r)
    ) == ["e2"]


def test_two_hops_earlier_than_seed():
    rows = view(
        "白石对应北塔。",
        "云庭对应白石。",
        "D42别名为云庭。",
        "云庭白石景。",
        "云庭白石图。",
        "云庭白石画。",
        "尾。",
    )
    assert run(rows, 4) == ["e0", "e1"]


def test_no_date_only_bridge():
    rows = view("D42日期为明天。", "明天对应红色。", "明天对应白色。", "明天对应灰色。", "尾。")
    assert run(rows, 4) == []


@pytest.mark.parametrize("order", [False, True])
@pytest.mark.parametrize(
    "pair",
    [
        ("D42指向“霜竹谷”。", "霜竹谷的编号为P73。"),
        ("D42名称为霜竹谷。", "P73引用「霜竹谷」。"),
        ("D42绑定霜竹谷。", "霜竹谷对应P73。"),
        ("“霜竹谷”的编号是D42。", "P73选用霜竹谷。"),
    ],
)
def test_cross_identifier(order, pair):
    rows = view(*(pair[::-1] if order else pair))
    assert run(rows) == ["e0" if order else "e1"]
    assert run(rows, 1) == []


@pytest.mark.parametrize(
    "extra",
    [
        "P73展板写有霜竹谷。",
        "P73来源未定。霜竹谷对应白石。",
        "霜竹谷对应D420。",
        "霜竹谷对应P73，另用K6。",
        "霜竹谷地对应P73。",
        "P73只作背景，霜竹谷风景。",
    ],
)
def test_no_literal_foreign_join(extra):
    assert run(view("D42指向“霜竹谷”。", extra)) == []


@pytest.mark.parametrize("name", ["五月二日", "2026年", "通用名称", "本周", "白", "default"])
def test_cross_identifier_weak_name(name):
    assert run(view(f"D42绑定“{name}”。", f"{name}对应P73。")) == []


def test_ambiguous_name_and_one_hop_cap():
    seed = "D42指向“霜竹谷”。"
    edge = "霜竹谷对应P73。P73绑定“云泉岭”。"
    assert run(view(seed, edge, "霜竹谷对应R71。")) == []
    assert run(view(seed, edge, "云泉岭对应R71。")) == ["e1"]
    assert run(view(seed, edge, "霜竹谷的公共标牌。")) == []


def test_unquoted_role_and_name_boundaries():
    seed = "D42选用霜竹谷。"
    assert run(view(seed, "霜竹谷的代码为P73。")) == ["e1"]
    assert run(view(seed, "北霜竹谷的代码为P73。")) == []
    assert run(view("D42名称为霜竹谷。", "P73仅在背景中提到“霜竹谷”。")) == []


def test_quoted_fields_in_forms_and_ambiguous_extra_record():
    req = "D42 目的库房：“薄荷庭”。"
    item = "P6 库房“薄荷庭”，温度六度。"
    assert run(view(req, item)) == ["e1"]
    assert run(view(req, item, "P8 库房“薄荷庭”，温度八度。")) == []
    assert run(view(req, "P6 仅供举例库房“薄荷庭”。")) == []
    assert run(view(req, "P6 放行。另附库房“薄荷庭”。")) == []
    assert run(view(req, item), limit=1) == []
