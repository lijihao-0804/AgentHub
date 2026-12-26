"""Public DEV and synthetic cases only."""

from copy import deepcopy

import pytest

from scripts.ctx43_blind import blind, compare
from scripts.ctx43_panel import answer, development
from scripts.ctx44_split import (
    CONTAINMENT,
    FAMILY,
    HISTORY,
    QUESTION_SOURCE,
    SAME_ITEM,
    _matches,
    exact_vote_agreement,
    screen,
)


def _case(family, target, lines):
    return dict(
        family=family,
        side="a",
        object=target,
        question=f"依据正式记录，{target}的最终结果是多少？",
        events=[dict(kind="source", text=line) for line in lines],
    )


_A = ["茶园春季第一次采摘已经结束", "仓库门锁已经更换", "调度室记录东站发车", "食堂完成备餐"]
_B = ["北岸观测点今日封闭", "船队沿江向西行驶", "会计已签署报表", "幼儿园开学了"]


def test_dev_and_signed_indices():
    rows = development()
    before = deepcopy(rows)
    assert screen(rows, []) == []
    assert screen([], rows) == []
    assert rows == before
    a, b = rows[:2]
    assert screen([a, b], [b]) == [(0, 0, FAMILY), (1, 0, FAMILY)]
    assert screen([a, b, a], []) == [(0, -3, FAMILY)]
    assert screen([a], [dict(rows[-1], family=a["family"].upper())]) == [(0, 0, FAMILY)]
    assert screen([a, dict(b, family=a["family"].upper())], []) == [(0, -2, FAMILY)]


def test_padded_dev_history_even_after_changing_question_and_order():
    a = next(row for row in development() if row["family"] == "memory-cutover")
    b = deepcopy(a)
    b.update(family="other-copy", question="能否说明现在适用哪种格式？", object="Z95")
    b["events"].reverse()
    for event in b["events"]:
        event["text"] = event["text"].replace(a["object"], "Z95")
    b["events"].extend(dict(kind="memory", text=t) for t in _B)
    assert screen([a], [b]) == [(0, 0, CONTAINMENT)]
    assert screen([b, a], []) == [(0, -2, CONTAINMENT)]


def test_question_alone_allowed_shared_source_blocked():
    a = _case("garden-pick", "A1", _A)
    b = _case("river-trip", "R2", _B)
    assert screen([a], [b]) == []
    b["events"][0]["text"] = _A[0] + "。"
    assert screen([a], [b]) == [(0, 0, QUESTION_SOURCE)]
    assert screen([a, b], []) == [(0, -2, QUESTION_SOURCE)]
    assert screen([a], [_case("misc-qa", "A1", _B)]) == [(0, 0, SAME_ITEM)]


def test_reordering_and_number_mask():
    a = _case("garden-pick", "A1", [s + "第12批" for s in _A])
    b = _case("garden-new", "R2", [s + "第３０批" for s in reversed(_A)])
    b["question"] = "请再描述一下。"
    assert screen([a], [b]) == [(0, 0, HISTORY)]


def test_containment_at_four_of_five_with_minor_edit_and_noise():
    a = _case("garden-pick", "A1", _A + ["议员抵达港口"])
    b = _case("garden-new", "R2", _B + _A)
    b["question"] = "请说明最后发生了什么。"
    b["events"][4]["text"] += "了"
    assert screen([a], [b]) == [(0, 0, CONTAINMENT)]
    b["events"].pop()
    assert screen([a], [b]) == []


def test_matching_is_injective_and_not_greedy():
    assert _matches([[0, 1], [0], [2]]) == 3
    assert _matches([[0], [0], [0], [0]]) == 1
    a = _case("garden-pick", "A1", [_A[0]] * 4)
    b = _case("river-trip", "R2", _B + [_A[0]])
    b["question"] = "请说出航线。"
    assert screen([a], [b]) == []


def test_blind_votes_aligned_by_private_row_not_ticket_or_order():
    rows = [row for row in development() if row["family"] == "research-exposure"]
    ballots = []
    for k in range(2):
        _, index = blind(rows, 42 + k)
        votes = [
            dict(answer(rows[i]["gold"]), ticket=t, refs=rows[i]["gold"]["groups"][k])
            for t, i in index.items()
        ]
        assert compare(rows, index, votes) == []
        ballots.append({index[v["ticket"]]: v for v in votes})
    for i in range(2):
        a, b = (ballot[i] for ballot in ballots)
        assert not exact_vote_agreement(a, b)
        assert exact_vote_agreement(a, dict(b, refs=a["refs"][::-1]))


@pytest.mark.parametrize(
    "patch",
    [
        {"refs": ["e1", "e1"]},
        {"refs": ["e2"]},
        {"action": "write"},
        {"value": "其他"},
        {"ticket": ""},
        {"refs": [[]]},
        {"alias_map": {}},
    ],
)
def test_disagreement_and_invalid_votes(patch):
    a = dict(action="deny", value=None, refs=["e1"], ticket="t")
    assert exact_vote_agreement(a, dict(a, value="", ticket="u"))
    assert not exact_vote_agreement(a, dict(a, **patch))
