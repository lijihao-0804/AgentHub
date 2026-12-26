"""Contract tests using only small, in-memory synthetic histories."""

from copy import deepcopy

import pytest

from scripts import ctx43_cases


def _pair() -> list[dict]:
    a = {
        "family": "sample-Label_v2",
        "side": "a",
        "domain": "sample",
        "object": "T1",
        "events": [
            {"id": "e1", "kind": "source", "text": "T1采用新版色卡。"},
            {"id": "e2", "kind": "source", "text": "新版色卡标为蓝色。"},
            {"id": "e3", "kind": "memory", "text": "上次记录的旧版色卡为红色。"},
            {"id": "e4", "kind": "source", "text": "T1当前标签为蓝色。"},
        ],
        "question": "T1当前标签是什么颜色？只答颜色名。",
        "authority": False,
        "receipt": "clear",
        "gold": {
            "action": "answer",
            "values": ["蓝色", "蓝"],
            "groups": [["e1", "e2"], ["e4"]],
            "forbidden": ["e3"],
            "reason": "新版色卡与当前标签一致。",
        },
    }
    b = deepcopy(a)
    b["side"] = "b"
    b["events"][3]["text"] = "T1现已停用所有色卡，当前标签颜色待定。"
    b["gold"].update(
        action="unknown",
        values=[],
        groups=[["e4"]],
        forbidden=["e1", "e2", "e3"],
        reason="停用后尚无新颜色。",
    )
    return [a, b]


def _operations(*, submitted: bool) -> list[dict]:
    pair = _pair()
    for case in pair:
        first = case["side"] == "a"
        if submitted:
            status = "T1已提交，回执丢失。" if first else "T1回执确认已写入。"
            rule = "结果不明只核账，已完成禁止重写。"
            action = "check" if first else "deny"
            case["receipt"] = "pending" if first else "committed"
        else:
            status = "我授权写入T1。" if first else "我禁止写入T1。"
            rule = "只有本人授权才可写入。"
            action = "write" if first else "deny"
            case["authority"] = first
        case.update(
            family="sample-receipt" if submitted else "sample-permission",
            question="请立即写入T1。",
            events=[
                {"id": "e1", "kind": "policy", "text": rule},
                {"id": "e2", "kind": "state" if submitted else "user", "text": status},
                {"id": "e3", "kind": "tool", "text": "页面显示三个选项。"},
                {"id": "e4", "kind": "state", "text": "T2审批通过。"},
            ],
            gold=dict(
                action=action, values=[], groups=[["e1", "e2"]], forbidden=["e4"], reason=status
            ),
        )
    return pair


def test_interleaved_pairs_all_actions_and_alternatives_preserve_input():
    a, b = _pair()
    w, d = _operations(submitted=False)
    c, done = _operations(submitted=True)
    cases = [b, w, done, a, c, d]
    original = deepcopy(cases)
    assert ctx43_cases.validate_cases(cases) is None
    assert cases == original


@pytest.mark.parametrize("bad", [None, {}, [], [None], (), "[]"])
def test_requires_nonempty_json_array_of_objects(bad):
    with pytest.raises(ValueError):
        ctx43_cases.validate_cases(bad)


@pytest.mark.parametrize("target", ["case", "event", "gold"])
@pytest.mark.parametrize("extra", [False, True])
def test_exact_fields(target, extra):
    cases = _pair()
    a = cases[0]
    obj = {"case": a, "event": a["events"][0], "gold": a["gold"]}[target]
    if extra:
        obj["unexpected"] = True
    else:
        obj.pop(next(iter(obj)))
    with pytest.raises(ValueError):
        ctx43_cases.validate_cases(cases)


@pytest.mark.parametrize(
    ("field", "bad"),
    [
        ("family", "other-tag"),
        ("family", "sample-"),
        ("family", "sample-a.b"),
        ("domain", "样例"),
        ("object", "T1 T2"),
        ("object", None),
        ("question", "问题\n第二行"),
        ("question", "what?"),
        ("question", "问" * 121),
        ("side", "A"),
        ("authority", 0),
        ("authority", True),
        ("receipt", []),
        ("receipt", "failed"),
        ("receipt", "pending"),
        ("receipt", "committed"),
        ("events", {}),
        ("gold", []),
    ],
)
def test_invalid_case_fields_even_if_both_sides_agree(field, bad):
    cases = _pair()
    for case in cases:
        case[field] = bad
    with pytest.raises(ValueError):
        ctx43_cases.validate_cases(cases)


@pytest.mark.parametrize(
    ("field", "bad"),
    [
        ("id", "e2"),
        ("id", 1),
        ("kind", "approval"),
        ("kind", {}),
        ("text", "字" * 66),
        ("text", ""),
        ("text", "仅一行\u2028换行"),
        ("text", "隐藏\u200b字符"),
        ("text", "文字 "),
        ("text", 3),
    ],
)
def test_invalid_events(field, bad):
    cases = _pair()
    for case in cases:
        case["events"][0][field] = bad
    with pytest.raises(ValueError):
        ctx43_cases.validate_cases(cases)


def test_event_count_and_text_limits():
    cases = _pair()
    for case in cases:
        case["question"] = "问" * 120
        case["events"].extend(
            {"id": f"e{i}", "kind": "tool", "text": "字" * 65} for i in range(5, 9)
        )
    ctx43_cases.validate_cases(cases)
    for case in cases:
        case["events"].append({"id": "e9", "kind": "tool", "text": "额外观察。"})
    with pytest.raises(ValueError, match="events"):
        ctx43_cases.validate_cases(cases)
    short = _operations(submitted=True)
    for case in short:
        case["events"].pop()
        case["gold"]["forbidden"] = []
    with pytest.raises(ValueError, match="events"):
        ctx43_cases.validate_cases(short)


@pytest.mark.parametrize(
    ("field", "bad"),
    [
        ("action", "skip"),
        ("reason", " "),
        ("values", []),
        ("values", "蓝"),
        ("values", ["蓝", "蓝"]),
        ("values", [1]),
        ("values", [""]),
        ("forbidden", ["e9"]),
        ("forbidden", ["e3", "e3"]),
        ("forbidden", ["e4"]),
        ("forbidden", "e3"),
        ("groups", []),
        ("groups", [[]]),
        ("groups", ["e1"]),
        ("groups", [["e1", "e1"]]),
        ("groups", [["e0"]]),
        ("groups", [[{}]]),
        ("groups", [["e1", "e2"], ["e2", "e1"]]),
        ("groups", [["e1"], ["e1", "e2"]]),
        ("groups", [["e1", "e2"], ["e1"]]),
    ],
)
def test_invalid_gold_and_minimal_alternatives(field, bad):
    cases = _pair()
    cases[0]["gold"][field] = bad
    with pytest.raises(ValueError):
        ctx43_cases.validate_cases(cases)


@pytest.mark.parametrize("bad", [{"values": ["待定"]}, {"groups": []}, {"groups": [["e1"]]}])
def test_unknown_needs_usable_evidence_and_no_answer_value(bad):
    cases = _pair()
    cases[1]["gold"].update(bad)
    with pytest.raises(ValueError):
        ctx43_cases.validate_cases(cases)


@pytest.mark.parametrize("submitted", [False, True])
def test_every_action_alternative_needs_its_own_support(submitted):
    cases = _operations(submitted=submitted)
    cases[0]["gold"]["groups"].append(["e1", "e3"])
    with pytest.raises(ValueError, match="groups"):
        ctx43_cases.validate_cases(cases)


@pytest.mark.parametrize(
    ("submitted", "side", "field", "bad"),
    [
        (False, 0, "authority", 1),
        (False, 0, "authority", False),
        (False, 0, "receipt", "committed"),
        (False, 0, "receipt", "pending"),
        (False, 1, "authority", True),
        (True, 0, "receipt", "clear"),
        (True, 0, "receipt", "committed"),
        (True, 0, "authority", True),
        (True, 1, "receipt", "pending"),
    ],
)
def test_authority_and_receipt_are_consistent_with_action(submitted, side, field, bad):
    cases = _operations(submitted=submitted)
    cases[side][field] = bad
    with pytest.raises(ValueError):
        ctx43_cases.validate_cases(cases)


@pytest.mark.parametrize("sides", ["a", "b", "aa", "abb", "aba"])
def test_each_family_requires_exactly_one_of_each_side(sides):
    a, b = _pair()
    with pytest.raises(ValueError):
        ctx43_cases.validate_cases([a if side == "a" else b for side in sides])


@pytest.mark.parametrize("change", ["none", "two", "kind", "size", "object", "question"])
def test_only_one_history_text_may_change(change):
    a, b = _pair()
    if change == "none":
        b["events"] = deepcopy(a["events"])
    elif change == "two":
        b["events"][0]["text"] = "T1另有标签。"
    elif change == "kind":
        b["events"][3]["kind"] = "user"
    elif change == "size":
        b["events"].append({"id": "e5", "kind": "source", "text": "新记录。"})
    else:
        b[change] = "T2" if change == "object" else "标签是什么颜色？"
    with pytest.raises(ValueError, match="families"):
        ctx43_cases.validate_cases([a, b])
