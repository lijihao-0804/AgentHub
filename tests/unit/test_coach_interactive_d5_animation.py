"""Public animation catalog at InterviewForge 1659fcbab."""

from hashlib import sha256

import pytest

from packages.agent_templates import animation_tool
from packages.core.animation_catalog import ANIMATIONS, show_animation


def test_menu_matches_verified_solution_frames():
    menu = animation_tool.animation_menu()
    assert len(ANIMATIONS) == 211
    assert menu.split("|") == [f"{pid}:{ANIMATIONS[pid]}" for pid in sorted(ANIMATIONS)]
    # Digest of the independently scanned, numerically sorted IF frame IDs and titles.
    assert sha256(menu.encode()).hexdigest() == (
        "f2a0416fc9a649a98bea7afc716ffef0da7f398681af7f059eb7e901737b9570"
    )
    assert {16, 110, 179, 221, 297, 380, 460, 470, 662, 706, 2035} <= ANIMATIONS.keys()
    assert ANIMATIONS[460] == "LFU 缓存"
    with pytest.raises(TypeError):
        ANIMATIONS[460] = "changed"


def test_tool_only_returns_fresh_public_references():
    assert animation_tool.show_animation is show_animation
    assert "show_animation" in animation_tool.__all__
    for pid in ANIMATIONS:
        block = show_animation(pid)
        assert block == {"type": "animation", "problem_id": pid}
        assert show_animation(pid) is not block


def test_exclude_solutions_without_frames_and_non_integer_ids():
    for pid in (82, 83, 88, 92, 103, 143, 165, 232, 415, 695, 704, 0, -1, 99999):
        assert show_animation(pid) is None
    for value in (True, False, 1.0, "1", None, [], {"problem_id": 1}):
        assert show_animation(value) is None
