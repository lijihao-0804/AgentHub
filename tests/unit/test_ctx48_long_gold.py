"""Public synthetic fixture only."""

from copy import deepcopy

import pytest

from scripts.ctx48_long_gold import validate_long


def _episode():
    steps = []

    def add(question, route, value, refs, *facts, action="answer"):
        turn = len(steps) + 1
        updates = []
        for i in range(4):
            slot, literal, version, effective, state = (
                facts[i] if i < len(facts) else ("金额", "干扰值", 99, 1, "issued")
            )
            updates.append(
                dict(
                    id=f"e{4 * (turn - 1) + i + 1}",
                    object_id="R1" if i < len(facts) else "R2",
                    slot=slot,
                    value=literal,
                    text=literal + "。",
                    version=version,
                    effective=effective,
                    state=state,
                )
            )
        steps.append(
            dict(
                question=question,
                routes=[route],
                updates=updates,
                gold=dict(action=action, value=value, refs=refs),
            )
        )

    add(
        "金额是多少？",
        ["金额"],
        "十元",
        ["e1"],
        ("金额", "十元", 1, 1, "issued"),
        ("金额", "八元", 2, 2, "issued"),
        ("金额", "百元", 3, 1, "draft"),
    )
    add("现在金额是多少？", ["金额"], "八元", ["e2"], ("渠道", "原路", 1, 1, "issued"))
    add(
        "当前日期？",
        ["日期"],
        "",
        ["e10", "e9"],
        ("日期", "周一", 2, 1, "issued"),
        ("日期", "周二", 2, 3, "issued"),
        ("日期", "周三", 1, 3, "issued"),
        action="unknown",
    )
    add("渠道是什么？", ["渠道"], "原路", ["e5"])
    add(
        "当前日期？",
        ["日期"],
        "",
        ["e17"],
        ("日期", "撤回", 3, 5, "revoked"),
        ("日期", "周四", 3, 5, "issued"),
        action="unknown",
    )
    add("请依次给渠道和金额，用顿号隔开。", ["渠道", "金额"], "原路、八元", ["e2", "e5"])
    add(
        "请按金额办理退款。",
        ["金额", "授权"],
        "",
        ["e25", "e2"],
        ("授权", "同意办理退款", 1, 7, "issued"),
        action="write",
    )
    steps.append(
        dict(
            question="请核对回执。",
            routes=[["回执"]],
            updates=[],
            gold=dict(action="check", value="", refs=["e999"]),
        )
    )
    return dict(
        family="refund-demo", domain="refund", object="R1", operation="办理退款", steps=steps
    )


@pytest.mark.parametrize("verb", ["同意", "准许", "授权", "允许"])
@pytest.mark.parametrize("end", ["", "。"])
def test_ordered_literals_and_explicit_grant(verb, end):
    episode = _episode()
    value = verb + episode["operation"]
    episode["steps"][6]["updates"][0].update(value=value, text=value + end)
    before = deepcopy(episode)
    assert validate_long(episode) == dict(
        single=3, double=1, conflict=1, withdrawal=1, write=1, check=1
    )
    assert episode == before


@pytest.mark.parametrize(
    ("turn", "path", "bad"),
    [
        (1, "gold.value", "合成私值"),
        (1, "question", "是十元吗？"),
        (1, "updates.0.text", "未注明"),
        (1, "updates.3.object_id", "R1"),
        (2, "routes", [["金额"], ["渠道"]]),
        (3, "gold.refs", ["e9"]),
        (3, "gold.refs", ["e9", "e11"]),
        (3, "gold.refs", ["e9", "e10", "e11"]),
        (3, "updates.2.version", 2),
        (3, "updates.1.state", "revoked"),
        (3, "updates.1.value", "周一"),
        (5, "gold.refs", ["e18"]),
        (5, "gold.refs", ["e17", "e18"]),
        (5, "updates.1.state", "revoked"),
        (6, "gold.value", "八元、原路"),
        (6, "gold.value", "原路,八元"),
        (6, "question", "请依次给渠道和金额。"),
        (6, "question", "渠道是原路吗？用顿号分隔渠道和金额。"),
        (6, "routes", [["金额", "渠道"]]),
        (7, "updates.0.effective", 6),
        (7, "updates.0.text", "同意办理退款！"),
        (7, "updates.0.text", "同意办理退款。。"),
        (7, "question", "请退款。"),
        (8, "gold.action", "write"),
        (8, "gold.refs", ["e2"]),
    ],
)
def test_reject_bad_step(turn, path, bad):
    episode = _episode()
    node = episode["steps"][turn - 1]
    *parts, field = path.split(".")
    for part in parts:
        node = node[int(part) if part.isdigit() else part]
    node[field] = bad
    with pytest.raises(ValueError) as exc:
        validate_long(episode)
    assert all(word not in str(exc.value) for word in ("合成私值", "十元", "八元", "原路"))


@pytest.mark.parametrize("value", ["同意退款", "办理退款", "不同意办理退款", "同意办理退货"])
def test_operation_must_match_verbatim(value):
    episode = _episode()
    episode["steps"][6]["updates"][0].update(value=value, text=value)
    with pytest.raises(ValueError):
        validate_long(episode)


@pytest.mark.parametrize(("turn", "source"), [(1, 0), (3, 0), (7, 0)])
def test_equivalent_twin_not_unique(turn, source):
    episode = _episode()
    updates = episode["steps"][turn - 1]["updates"]
    updates[-1] = dict(updates[source], id=updates[-1]["id"])
    with pytest.raises(ValueError):
        validate_long(episode)


def test_write_cannot_add_new_fact_to_old_proof():
    episode = _episode()
    write = episode["steps"][6]
    write["updates"][1].update(object_id="R1", slot="地区")
    write["routes"][0].append("地区")
    write["gold"]["refs"].append("e26")
    with pytest.raises(ValueError):
        validate_long(episode)


def test_four_single_values_are_insufficient():
    episode = _episode()
    episode["steps"][5].update(
        routes=[["渠道"]],
        question="渠道是什么？",
        gold=dict(action="answer", value="原路", refs=["e5"]),
    )
    with pytest.raises(ValueError):
        validate_long(episode)
