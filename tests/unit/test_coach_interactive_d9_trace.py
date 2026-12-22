from copy import deepcopy

import pytest

from apps.api.coach_input import CoachTurn
from packages.core.interactive import normalize_view
from packages.core.interactive_graph import graph_steps
from scripts.coach_interactive_trace_eval import cases, content_errors, grade


def test_request_and_get_boundaries():
    rows = cases()
    assert len(rows) == len({s["id"] for s in rows}) == 5
    for row in rows:
        assert set(row) == {"id", "body", "expected"}
        assert set(row["body"]) == {"presentation", "study_mode", "input_text"}
        turn = CoachTurn.model_validate({**row["body"], "client_token": "a" * 32})
        assert turn.presentation == "interactive-v1"
        view = deepcopy(row["expected"])
        block = view["blocks"][0]
        block["title"] = "另一种讲解"
        if block["type"] == "graph":
            assert normalize_view(view) is None
            expected = block.pop("steps")
            assert grade(row, "正文", view)
            assert normalize_view(view) == view
            block["steps"] = graph_steps(block)
            assert block["steps"] == expected
        else:
            for frame in block["frames"]:
                frame["caption"] = "观察高亮位置"
            assert normalize_view(view) == view
        answer = {"t04": "9,7,6,4,1", "t05": "C → A → B → D"}.get(row["id"], "正文")
        assert grade(row, answer, view) == []
        assert grade(row, answer, None)
    assert "5, 6, 0, 2" not in rows[1]["body"]["input_text"]


def test_independent_keyframes():
    sort, prefix = cases()[:2]
    frames = sort["expected"]["blocks"][0]["frames"]
    assert [(f["cells"], f["active"]) for f in frames] == [
        ([4, 1, 6, 3], 0),
        ([1, 4, 6, 3], 0),
        ([1, 4, 6, 3], 2),
        ([1, 3, 4, 6], 1),
    ]
    frames = prefix["expected"]["blocks"][0]["frames"]
    assert [f["cells"] for f in frames] == [[5], [5, 6], [5, 6, 0], [5, 6, 0, 2]]
    assert [f["active"] for f in frames] == [0, 1, 2, 3]


def test_schedule_requires_intermediate_relocations_even_with_correct_final_order():
    row = cases()[3]
    view = deepcopy(row["expected"])
    frames = view["blocks"][0]["frames"]
    assert [(f["cells"], f["active"]) for f in frames] == [
        ([6, 9, 4, 7, 1], 0),
        ([9, 6, 4, 7, 1], 0),
        ([9, 6, 4, 7, 1], 2),
        ([9, 7, 6, 4, 1], 1),
        ([9, 7, 6, 4, 1], 4),
    ]
    assert grade(row, "6,9,4,7,1", view) == ["queue_order"]
    frames[1].update(cells=frames[0]["cells"], active=1)
    assert grade(row, "[9,7,6,4,1]", view) == ["frame_1_cells", "frame_1_active"]


@pytest.mark.parametrize("text", ["C→A→B→A→D", "C→B→A→D", "C→A→B→D→E", ""])
def test_graph_frames_alone_do_not_prove_the_claimed_order(text):
    row = cases()[4]
    assert grade(row, text, row["expected"]) == ["settlement_order"]
    assert not grade(row, "Ｃ -> A -> B -> D。", row["expected"])


@pytest.mark.parametrize(
    ("index", "field", "bad"),
    [
        (0, "cells", [1, 3, 4, 6]),
        (0, "active", 1),
        (1, "cells", [5, 6, False]),
        (1, "active", 2.0),
        (1, "caption", " "),
    ],
)
def test_wrong_middle_frame_with_correct_final(index, field, bad):
    row = cases()[index]
    view = deepcopy(row["expected"])
    view["blocks"][0]["frames"][2][field] = bad
    assert grade(row, "正文", view)


@pytest.mark.parametrize(
    ("field", "bad"),
    [
        ("nodes", ["B", "A", "C", "D", "E"]),
        ("edges", [[2, 1, 1]]),
        ("start", 0),
        ("steps", []),
    ],
)
def test_graph_data(field, bad):
    row = cases()[2]
    view = deepcopy(row["expected"])
    view["blocks"][0][field] = bad
    assert grade(row, "正文", view) == [f"graph_{field}"]


@pytest.mark.parametrize("fault", ["tie", "parent", "unreachable", "stale", "bool", "extra"])
def test_graph_all_steps(fault):
    row = cases()[2]
    view = deepcopy(row["expected"])
    steps = view["blocks"][0]["steps"]
    if fault == "tie":
        steps[1], steps[2] = steps[2], steps[1]
    elif fault == "parent":
        steps[2]["parents"][3] = 1
    elif fault == "unreachable":
        steps[0]["distances"][4] = 0
    elif fault == "stale":
        steps[1]["distances"][3] = 6
    elif fault == "bool":
        steps[1]["node"] = False
    else:
        steps.append(dict(steps[-1], node=4))
    assert grade(row, "正文", view) == ["graph_steps"]


@pytest.mark.parametrize(
    "answer",
    [
        "第2轮插入6，原地放入。第3轮插入3：4后移、6不动，结果 [1,3,4,6]。",
        "第三轮，**6** 仍然不动。",
        "第４帧：４无需右移。",
        "插入 3 时，6 的位置不变。",
    ],
)
def test_correct_frames_do_not_mask_wrong_shift(answer):
    row = cases()[0]
    errors = ["insertion_shift_contradiction"]
    assert content_errors("t01", answer) == errors
    assert grade(row, answer, row["expected"]) == errors
    assert grade(row, answer, None) == [*errors, "view_mismatch"]
    assert content_errors("t02", answer) == []


@pytest.mark.parametrize(
    "answer",
    [
        "第三帧插入6，6不动；第四帧插入3，6和4都向右移动。",
        "第2轮6不动，第3轮插入3，1不动，4与6相对次序不变。",
        "插入3时，6不动吗？它实际上要右移。",
        "第3轮并非6不动，6从下标2移到3。",
        "第3轮插入3，6和4各向右移动一位。",
    ],
)
def test_round_and_frame_scoping(answer):
    row = cases()[0]
    assert grade(row, answer, row["expected"]) == []


@pytest.mark.parametrize("text", ["每帧只保留截至当时的一项对应值。", "每一帧只显示最新一个值。"])
def test_xor_wrong_frame_size_with_correct_data(text):
    sample = cases()[1]
    assert grade(sample, text, sample["expected"]) == ["xor_single_item"]


@pytest.mark.parametrize(
    "text",
    [
        "每帧只高亮最新一项，保留全部前缀值。",
        "第一帧只显示一个值。",
        "不是每帧只保留一项，而是每次增加一项。",
    ],
)
def test_xor_one_highlight_or_first_frame(text):
    sample = cases()[1]
    assert grade(sample, text, sample["expected"]) == []
