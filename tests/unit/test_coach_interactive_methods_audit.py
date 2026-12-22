"""Public IF a31020530 player invariants at the two model-facing boundaries."""

import json

import pytest

from packages.agent_runtime.interactive import resolve_interactive
from packages.agent_templates.interactive import rendering_task
from packages.core.animation_catalog import ANIMATIONS
from packages.core.animation_methods import ANIMATION_METHODS
from packages.core.interactive_selection import selected_state

EVENT = {"run_id": "a0000000-1234-4abc-8000-111111111111", "block": 0, "frame": 0}


def animation(problem):
    return json.dumps({"v": 1, "blocks": [{"type": "animation", "problem_id": problem}]})


def test_public_routes_keep_their_method_and_reject_neighboring_players():
    assert len(ANIMATIONS) == len(set(ANIMATIONS.values())) == 211
    previous = max(ANIMATIONS)
    for problem, title in ANIMATIONS.items():
        question = f"请演示{title}"
        choice = animation(problem)
        view = resolve_interactive(choice, None, question)
        assert view is not None, problem
        assert resolve_interactive(choice, previous, question) is None, problem
        assert resolve_interactive(animation(previous), None, question) is None, problem
        state = selected_state(view, EVENT)
        assert state == {
            "type": "animation",
            "problem_id": problem,
            "title": title,
            "method": ANIMATION_METHODS[problem],
        }
        assert state["method"] in rendering_task(question, question, None), problem
        previous = problem


@pytest.mark.parametrize(
    ("problem", "facts"),
    [
        (34, ("半开", "首个大于", "减一")),
        (45, ("逐项", "最远", "边界")),
        (146, ("容量2", "移头", "淘汰尾部")),
        (215, ("k=2", "首元素", "降序分区")),
        (347, ("k=2", "分桶", "从高到低")),
        (370, ("右端后一位", "反向", "前缀")),
        (460, ("升频", "桶尾", "最低频次", "桶首")),
        (470, ("48", "23", "输出3")),
    ],
)
def test_selected_method_preserves_visible_boundaries_and_fixed_presets(problem, facts):
    question = f"请演示第{problem}题"
    view = resolve_interactive(animation(problem), problem, question)
    assert view is not None
    state = selected_state(view, {**EVENT, "frame": 1, "cue": "某次播放的说明"})
    assert state is not None
    assert all(fact in state["method"] for fact in facts), state["method"]
    assert state["method"] in rendering_task(question, question, problem)
