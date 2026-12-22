from copy import deepcopy

import pytest

from apps.api.coach_input import CoachTurn
from packages.core.interactive import normalize_view
from scripts.coach_interactive_blocks_eval import cases, grade


def test_independent_turns():
    rows = cases()
    assert len(rows) == len({row["id"] for row in rows}) == 4
    for row in rows:
        assert set(row) == {"id", "body", "expected"}
        assert set(row["body"]) == {"presentation", "input_text", "study_mode"}
        turn = CoachTurn.model_validate({**row["body"], "client_token": "a" * 32})
        assert turn.presentation == "interactive-v1"
        assert turn.study_mode == "auto"
        assert normalize_view(row["expected"]) == row["expected"]
    rows[1]["expected"]["blocks"][0]["labels"].clear()
    assert cases()[1]["expected"]["blocks"][0]["labels"] == ["甲", "乙", "丙"]


@pytest.mark.parametrize("sample", cases(), ids=lambda row: row["id"])
def test_titles_and_prose_are_not_gold_text(sample):
    view = deepcopy(sample["expected"])
    for block in view["blocks"]:
        if "title" in block:
            block["title"] = "另一个标题"
    before = deepcopy(view)
    assert grade(sample, "", view) == []
    assert view == before
    assert grade(sample, "完整正文", None) == ["view_mismatch"]


@pytest.mark.parametrize("index", [1, 3])
def test_block_order_and_partial_output(index):
    sample = cases()[index]
    view = deepcopy(sample["expected"])
    view["blocks"].reverse()
    assert grade(sample, "说明", view)
    view["blocks"].pop()
    assert grade(sample, "说明", view) == ["block_count"]


@pytest.mark.parametrize(
    ("index", "position", "key", "bad"),
    [
        (0, 0, "active", 3),
        (0, 0, "items", ["捏坯", "上釉", "晾干", "烧制"]),
        (1, 0, "values", [8, 2, 5]),
        (1, 1, "values", [-3, False, 2]),
        (1, 1, "labels", ["乙", "甲", "丙"]),
        (2, 0, "columns", ["书名", "书架", "册数"]),
        (2, 0, "rows", [["山风", 1, "西架"], ["春雨", 3, "东架"]]),
        (2, 0, "rows", [["春雨", "3", "东架"], ["山风", 1, "西架"]]),
        (3, 0, "problem_id", 716),
        (3, 1, "active", True),
        (3, 1, "active", 1.0),
    ],
)
def test_ordered_data(index, position, key, bad):
    sample = cases()[index]
    view = deepcopy(sample["expected"])
    view["blocks"][position][key] = bad
    assert grade(sample, "说明", view) == [f"block_{position}_data"]


@pytest.mark.parametrize(
    "text",
    [
        "put(1,1)、put(2,2)，此时从表头到尾部为 1、2。",
        "put(8,4)，put(5,3) 后头→尾：[8,5]。",
    ],
)
def test_stale_lru_head_with_correct_cards(text):
    sample = cases()[3]
    assert grade(sample, text, sample["expected"]) == ["lru_stale_head"]


@pytest.mark.parametrize(
    "text",
    [
        "put(1,1)、put(2,2)，从表头到尾部为 2、1。",
        "put(1,1)、put(2,2)，get(1) 后从表头到尾部为 1、2。",
        "put(1,1)、put(2,2)，从表头到尾部为 1、2 吗？",
    ],
)
def test_lru_order_scope(text):
    sample = cases()[3]
    assert grade(sample, text, sample["expected"]) == []
