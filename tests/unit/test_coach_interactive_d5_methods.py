"""Guard cues that distinguish the displayed algorithm from other valid solutions."""

import pytest

from packages.core.animation_catalog import ANIMATIONS
from packages.core.animation_methods import ANIMATION_METHODS


def test_method_coverage_and_public_text():
    assert ANIMATION_METHODS.keys() == ANIMATIONS.keys()
    for cue in ANIMATION_METHODS.values():
        assert 0 < len(cue) <= 32
        assert cue.isprintable() and cue == cue.strip()
        assert not any(marker in cue for marker in ("[", "]", "://", "<", ">"))
    with pytest.raises(TypeError):
        ANIMATION_METHODS[716] = "changed"


@pytest.mark.parametrize(
    ("problem_id", "required", "excluded"),
    [
        (146, ("哈希表", "双向链表", "移头", "淘汰尾部"), "频次"),
        (460, ("最低频次", "LRU"), "最大堆"),
        (716, ("双向链表", "索引最大堆", "同步删除", "最新入栈"), "辅助栈"),
        (155, ("辅助栈", "最小值"), "最大堆"),
        (215, ("快速选择", "分区"), "堆"),
        (283, ("快慢指针", "交换"), "补零"),
        (347, ("计数", "分桶"), "堆"),
        (302, ("二分", "边界"), "DFS"),
        (2035, ("折半枚举", "二分"), "背包"),
    ],
)
def test_visible_algorithm(problem_id, required, excluded):
    cue = ANIMATION_METHODS[problem_id]
    assert all(term in cue for term in required)
    assert excluded not in cue
