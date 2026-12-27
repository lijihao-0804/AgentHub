"""Only synthetic passages, including a direct hit in the middle of a path."""

from dataclasses import dataclass, replace
from itertools import permutations

import pytest

from packages.knowledge.chain_paths import reorder


@dataclass
class Passage:
    title: str
    body: str


def test_connects_both_sides_without_moving_the_direct_hit():
    start = Passage("Intake", "The inspection was assigned to Green Dock.")
    direct = Passage("Green Dock", "The operator sent file ZX-71.")
    bridge = Passage("Receipt", "ZX-71 was processed by River House.")
    end = Passage("River House", "The final auditor was Rowan.")
    noise = Passage("Other audit", "A final auditor visited last month.")
    pool = [direct, noise, bridge, start, end]
    base = [direct, noise, end, start]
    question = "Who was the final auditor of the inspection?"
    expected = reorder(question, pool, base)
    assert expected[0] is direct
    assert len(expected) == 4
    assert {id(p) for p in expected} == {id(p) for p in (direct, start, bridge, end)}
    for order in permutations(pool):
        assert reorder(question, order, base) == expected
    assert base == [direct, noise, end, start]


def test_chinese_entities_and_an_exact_code_bridge_beat_a_similar_code():
    head = Passage("发货单", "这次巡展装入陶木箱。")
    link = Passage("陶木箱", "外侧印有标签 BX93。")
    mismatch = Passage("旧票", "BX39 交由小乙办理。")
    transfer = Passage("签收台账", "编号 BX93 的材料已转交枫林社。")
    tail = Passage("枫林社", "接洽人为罗兰。")
    pool = (head, mismatch, link, transfer, tail)
    assert reorder("这次巡展的接洽人是谁？", pool, pool[:3] + (tail,)) == (
        head,
        link,
        transfer,
        tail,
    )


def test_no_anchor_or_no_specific_link_does_not_expand():
    rows = tuple(Passage(f"Status report {i}", f"The current status is {i}.") for i in range(8))
    assert reorder("Status?", rows, ()) == ()
    assert reorder("Status?", rows, rows[:4]) == rows[:4]
    assert reorder("", rows, rows[:1]) == rows[:1]
    assert reorder("Status?", rows + (replace(rows[0]),), rows[:2]) == rows[:2]


def test_repeated_mentions_do_not_fill_four_slots():
    root = Passage("Dispatch", "See Amber Shore.")
    answer = Passage("Amber Shore", "Approved by Kai.")
    rows = (root, answer, Passage("Note", "Also see Amber Shore."))
    assert reorder("Who approved?", rows, (root,)) == (root, answer)


def test_identity_and_work_bounds():
    rows = tuple(Passage(str(i), str(i)) for i in range(65))
    for pool, base in (
        (rows[:3], (replace(rows[0]),)),
        (rows[:3], (rows[0], rows[0])),
        (rows[:3] + rows[:1], rows[:1]),
        (rows, rows[:1]),
        (rows[:6], rows[:5]),
    ):
        with pytest.raises(ValueError):
            reorder("Where?", pool, base)
    with pytest.raises(ValueError):
        reorder("?" * 4097, rows[:3], rows[:1])
    large = (rows[0], Passage("Extra", "字" * 65536))
    assert reorder("Where?", large, large[:1]) == large[:1]
