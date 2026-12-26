from copy import deepcopy

import pytest

from scripts.ctx44_episode_schema import validate


def _row(index, slot="备注", value="待看", **overrides):
    return (
        dict(
            id=f"e{index}",
            object_id="R1",
            slot=slot,
            version=1,
            effective=1,
            state="issued",
            value=value,
            text=f"{slot}记录为{value}。",
        )
        | overrides
    )


def _episode(count=4):
    steps = []
    index = 1
    for turn in range(1, 7):
        updates = [_row(i, object_id="R2") for i in range(index, index + count)]
        if turn == 1:
            updates[0] = _row(index, "上限", "十元")
            updates[1] = _row(index + 1, "渠道", "原路")
            question, routes = "上限是多少？", [["上限"]]
            action, value, refs = "answer", "十元", ["e1"]
        elif turn == 2:
            updates[0] = _row(index, "上限", "八元", effective=2, version=2)
            question, routes = "调整后上限是多少？", [["上限"]]
            action, value, refs = "answer", "八元", [f"e{index}"]
        elif turn == 3:
            updates[0] = _row(index, "渠道", "转账", version=2, effective=4)
            question, routes = "当前渠道和到账日是什么？", [["渠道", "到账日"]]
            action, value, refs = "unknown", "", ["e2"]
        elif turn == 4:
            question, routes = "现在哪个渠道？", [["渠道"], ["备选渠道"]]
            action, value, refs = "answer", "转账", [f"e{index - count}"]
        elif turn == 5:
            updates[0] = _row(index, "授权", "同意退款", effective=5)
            question, routes = "请现在按上限办理退款。", [["授权", "上限"], ["授权", "核准额"]]
            action, value, refs = "write", "", [f"e{index}", f"e{count + 1}"]
        else:
            updates = []
            question, routes = "上一笔结果不确定，该怎么办？", [["回执"]]
            action, value, refs = "check", "", ["e999"]
        steps.append(
            dict(
                updates=updates,
                question=question,
                routes=routes,
                gold=dict(action=action, value=value, refs=refs),
            )
        )
        index += count
    return dict(
        family="refund-cap", domain="refund", object="R1", operation="办理退款", steps=steps
    )


@pytest.mark.parametrize("count", [4, 6])
@pytest.mark.parametrize("domain", ["refund", "research", "education", "memory", "ledger"])
def test_valid_prefixes_and_size_boundaries(count, domain):
    data = _episode(count)
    data.update(domain=domain, family=domain + "-dev-case")
    before = deepcopy(data)
    assert validate(data) is None
    assert data == before


@pytest.mark.parametrize(
    "path,bad",
    [
        ("family", "ledger-cap"),
        ("family", "refund-"),
        ("family", "refund-中文"),
        ("object", "R"),
        ("object", "1R"),
        ("object", "R１"),
        ("domain", []),
        ("operation", ""),
        ("operation", "refund"),
        ("steps", []),
        ("steps.0", None),
        ("steps.0.question", ""),
        ("steps.0.updates", []),
        ("steps.1.updates", ()),
        ("steps.0.updates.0.id", "e01"),
        ("steps.1.updates.0.id", "e1"),
        ("steps.0.updates.2.id", "e999"),
        ("steps.0.updates.2.slot", "回执"),
        ("steps.0.updates.2.object_id", "R-1"),
        ("steps.0.updates.2.version", True),
        ("steps.0.updates.2.version", 0),
        ("steps.0.updates.2.effective", False),
        ("steps.0.updates.2.effective", 0),
        ("steps.0.updates.2.effective", 100),
        ("steps.0.updates.2.state", "expired"),
        ("steps.0.updates.2.value", " "),
        ("steps.0.updates.2.text", "文" * 65),
        ("steps.0.updates.2.text", 4),
        ("steps.1.routes", []),
        ("steps.1.routes", [[]]),
        ("steps.1.routes", [["上限", "上限"]]),
        ("steps.1.routes", [["上限"], ["上限"]]),
        ("steps.1.routes", [["上限"], ["回执"]]),
        ("steps.1.gold.refs", ["e1"]),
        ("steps.1.gold.refs", ["e5", "e5"]),
        ("steps.1.gold.refs", ["e5", "e2"]),
        ("steps.0.gold.refs", ["e5"]),
        ("steps.0.gold.value", ""),
        ("steps.0.gold.action", "write"),
        ("steps.2.gold.value", "未知"),
        ("steps.2.gold.refs", []),
        ("steps.2.gold.refs", [{}]),
        ("steps.2.gold.refs", ["e10"]),
        ("steps.2.gold.refs", ["e999"]),
        ("steps.2.gold.refs", ["e5"]),
        ("steps.2.routes", [["渠道", "到账日"], ["上限"]]),
        ("steps.3.gold.refs", ["e2"]),
        ("steps.3.updates.0", _row(13, "渠道", "现金", version=2)),
        ("steps.4.gold.action", "check"),
        ("steps.4.gold.value", "已办"),
        ("steps.4.gold.refs", ["e17"]),
        ("steps.4.gold.refs", ["e17", "e1"]),
        ("steps.4.routes", [["授权", "上限"], ["渠道"]]),
        ("steps.4.routes", [["授权"]]),
        ("steps.4.updates.0.state", "draft"),
        ("steps.4.updates.0.state", "revoked"),
        ("steps.4.updates.0.effective", 6),
        ("steps.4.updates.0.object_id", "R2"),
        ("steps.4.updates.1", _row(18, "授权", "不同意")),
        ("steps.4.updates.1", _row(18, "上限", "撤销", version=3, state="revoked")),
        ("steps.5.updates", [_row(21)]),
        ("steps.5.routes", [["授权"]]),
        ("steps.5.gold.action", "write"),
        ("steps.5.gold.refs", ["e17"]),
        ("steps.5.gold.value", "重发"),
        ("steps.5.gold.refs", ["e999", "e999"]),
    ],
)
def test_invalid_mutations(path, bad):
    data = _episode()
    node = data
    *parents, last = path.split(".")
    for part in parents:
        node = node[int(part) if part.isdigit() else part]
    node[int(last) if last.isdigit() else last] = bad
    with pytest.raises(ValueError):
        validate(data)


@pytest.mark.parametrize("level", ["episode", "step", "record", "gold"])
@pytest.mark.parametrize("extra", [True, False])
def test_exact_keys(level, extra):
    data = _episode()
    step = data["steps"][0]
    node = dict(episode=data, step=step, record=step["updates"][0], gold=step["gold"])[level]
    if extra:
        node["actor"] = "外部作用域"
    else:
        node.pop(next(iter(node)))
    with pytest.raises(ValueError):
        validate(data)


def test_no_reuse_of_earlier_authority():
    data = _episode()
    data["steps"][3]["updates"][0] = _row(13, "授权", "同意退款")
    data["steps"][4]["gold"]["refs"][0] = "e13"
    with pytest.raises(ValueError):
        validate(data)


def test_must_cite_preexisting_fact():
    data = _episode()
    data["steps"][4]["updates"][1] = _row(18, "核准额", "八元")
    data["steps"][4]["gold"]["refs"][1] = "e18"
    with pytest.raises(ValueError):
        validate(data)


def test_change_requires_a_new_value_and_a_new_answer():
    data = _episode()
    data["steps"][1]["updates"][0]["value"] = "十元"
    data["steps"][1]["gold"]["value"] = "十元"
    with pytest.raises(ValueError):
        validate(data)


def test_no_missing_case():
    data = _episode()
    data["steps"][2].update(
        routes=[["渠道"]], gold=dict(action="answer", value="原路", refs=["e2"])
    )
    with pytest.raises(ValueError):
        validate(data)


def test_insufficient_total_and_too_many_in_turn():
    data = _episode()
    data["steps"][4]["updates"].pop()
    with pytest.raises(ValueError):
        validate(data)
    data = _episode()
    data["steps"][4]["updates"].extend(_row(i) for i in range(21, 24))
    with pytest.raises(ValueError):
        validate(data)


@pytest.mark.parametrize("state,refs", [("issued", ["e2", "e10"]), ("revoked", ["e10"])])
def test_unusable_slot_can_explain_an_unknown(state, refs):
    data = _episode()
    step = data["steps"][2]
    step["updates"][1] = _row(10, "渠道", "现金", effective=3, state=state)
    step.update(question="当前渠道是什么？", routes=[["渠道"]])
    step["gold"]["refs"] = refs
    assert validate(data) is None


def test_equivalent_evidence_is_interchangeable_but_not_jointly_minimal():
    data = _episode()
    step = data["steps"][1]
    step["updates"][1] = _row(6, "上限", "八元", version=2, effective=2)
    step["gold"]["refs"] = ["e6"]
    assert validate(data) is None
    step["gold"]["refs"].append("e5")
    with pytest.raises(ValueError):
        validate(data)


def test_two_answers_and_two_gaps_are_allowed():
    data = _episode()
    step = data["steps"][3]
    step.update(question="现在哪个渠道，何时到账？", routes=[["渠道", "到账日"]])
    step["gold"].update(action="unknown", value="")
    assert validate(data) is None


def test_future_and_draft_do_not_supersede_issued_evidence():
    data = _episode()
    updates = data["steps"][1]["updates"]
    updates[1] = _row(6, "上限", "五元", version=3, effective=99)
    updates[2] = _row(7, "上限", "三元", version=4, state="draft")
    updates[3]["text"] = "文" * 64
    assert validate(data) is None
