from copy import deepcopy

import pytest

from apps.api.coach_input import CoachTurn
from scripts.coach_interactive_eval import cases, grade


def test_six_independent_wire_cases():
    rows = cases()
    assert len(rows) == len({row["id"] for row in rows}) == 6
    for row in rows:
        assert set(row) == {"id", "body", "expected"}
        body = row["body"]
        assert set(body) <= {
            "presentation",
            "input_text",
            "study_mode",
            "teaching_step",
            "page_context",
        }
        turn = CoachTurn.model_validate({**body, "client_token": "a" * 32})
        assert turn.presentation == "interactive-v1"
        assert grade(row, "请看区间的变化。", deepcopy(row["expected"])) == []
    blocks = [row["expected"]["blocks"][0] for row in rows[:-1]]
    assert blocks[:2] == [{"type": "animation", "problem_id": p} for p in (146, 716)]
    assert [b["kind"] for b in blocks[2:]] == ["binary_search", "sliding_window", "array"]
    assert blocks[2]["target"] < 0
    assert blocks[2]["input"] == sorted(blocks[2]["input"])
    assert rows[-1]["expected"] is None
    blocks[2]["input"].clear()
    rows[0]["body"]["page_context"].clear()
    assert cases()[2]["expected"]["blocks"][0]["input"]
    assert cases()[0]["body"]["page_context"] == {"problem_id": 146}


@pytest.mark.parametrize("bad", [True, 1.0, "1"])
def test_exact_types_even_inside_arrays(bad):
    row = cases()[4]
    for key in ("v", "input"):
        view = deepcopy(row["expected"])
        if key == "v":
            view["v"] = bad
        else:
            view["blocks"][0]["input"][4] = bad
        assert grade(row, "移零。", view) == ["view_mismatch"]


def test_reject_malformed_missing_or_unrequested_views():
    rows = cases()
    row = rows[2]
    view = row["expected"]
    block = view["blocks"][0]
    for blocks in ([], [block, block], [dict(block, target=-5)], [dict(block, extra=0)]):
        assert grade(row, "二分。", dict(view, blocks=blocks)) == ["view_mismatch"]
    for wrong in (None, dict(view, extra=False), rows[0]["expected"]):
        assert grade(row, "二分。", wrong) == ["view_mismatch"]
    assert grade(rows[-1], "文字。", view) == ["view_mismatch"]


@pytest.mark.parametrize("text", [None, 1, "", " \t\n\u200b\ufeff"])
def test_missing_reply(text):
    assert grade(cases()[-1], text, None) == ["missing_reply"]


@pytest.mark.parametrize(
    "text",
    [
        "[[ui:none]]\n正文",
        '正文\n[[ui:{"v":1',
        "［［ＵＩ：none］］",
        "[[u\u200bi:none]]",
        "[[view:graph]]",
    ],
)
def test_control_leak(text):
    assert grade(cases()[-1], text, None) == ["control_leak"]
