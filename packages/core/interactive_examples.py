"""Reconstruct the selected frame of an InterviewForge coach-arrays.js example."""

from packages.core.interactive import normalize_view

_TOPICS = {
    "array": ("移动零", "快慢指针稳定交换"),
    "binary_search": ("二分查找", "闭区间二分，中点向下取整"),
    "sliding_window": ("无重复字符的最长子串", "滑动窗口，左界不回退"),
    "lru_cache": ("LRU 与 LFU", "按最近使用或使用频次淘汰"),
    "linked_list": ("反转链表", "保存后继再反转指针"),
    "tree": ("二叉树中序遍历", "左子树、根、右子树"),
    "graph": ("课程表与拓扑排序", "从入度为零的课程开始拓扑排序"),
    "dp": ("爬楼梯", "按最后一步分组递推"),
    "stack_queue": ("有效括号", "用栈匹配括号"),
    "code_trace": ("两数之和", "哈希表先查差值再记下标"),
}


def _example(value: object) -> dict | None:
    view = normalize_view({"v": 1, "blocks": [value]})
    if view is None or view["blocks"][0]["type"] != "example":
        return None
    return view["blocks"][0]


def _move_zeros(data: list[int], frame: int) -> dict | None:
    if frame > len(data):
        return None
    cells = data.copy()
    write = 0
    for read in range(frame):
        if cells[read] != 0:
            cells[read], cells[write] = cells[write], cells[read]
            write += 1
    if frame == len(data):
        return {"result": cells}
    if cells[frame] == 0:
        action = "跳过零，只移动R"
    elif write == frame:
        action = "非零数已就位，R和W一起前进"
    else:
        action = "交换R与W处的数，再一起前进"
    return {"cells": cells, "R": frame, "W": write, "action": action}


def _binary_search(data: list[int], target: int, frame: int) -> dict | None:
    left, right = 0, len(data) - 1
    found = -1
    while left <= right:
        mid = (left + right) // 2
        if frame == 0:
            return {
                "L": left,
                "M": mid,
                "R": right,
                "value": data[mid],
                "action": "比较中点值与目标",
            }
        frame -= 1
        if data[mid] == target:
            found = mid
            break
        if data[mid] < target:
            left = mid + 1
        else:
            right = mid - 1
    return {"result": found} if frame == 0 else None


def _window(data: str, frame: int) -> dict | None:
    if frame > len(data):
        return None
    last: dict[str, int] = {}
    left = best = start = 0
    for right, char in enumerate(data[:frame]):
        left = max(left, last.get(char, -1) + 1)
        last[char] = right
        if right + 1 - left > best:
            start, best = left, right + 1 - left
    if frame == len(data):
        return {"result": best, "start": start, "substring": data[start : start + best]}
    previous = last.get(data[frame])
    return {
        "L": left,
        "R": frame,
        "window": data[left:frame],
        "best": best,
        "candidate": data[frame],
        "previous": previous,
        "repeated": previous is not None and previous >= left,
        "action": "准备加入R处字符，当前窗口为[L,R)",
    }


def example_state(block: dict, frame: int, sample: dict | None) -> dict | None:
    """Return only the chosen input and its pre-action frame or final result.

    A preset alone identifies a topic. The browser's local options are unknown.
    """
    if type(frame) is not int or not 0 <= frame <= 4095:
        return None
    selected = _example(block)
    if selected is None:
        return None
    kind = selected["kind"]
    if sample is not None:
        selected = _example(sample)
        if selected is None or selected["kind"] != kind or "input" not in selected:
            return None
    title, algorithm = _TOPICS[kind]
    if "input" not in selected:
        if frame != 0:
            return None
        return {"title": title, "algorithm": algorithm, "position": "仅知主题，无精确播放位置"}

    data = selected["input"]
    if kind == "array":
        state = _move_zeros(data, frame)
    elif kind == "binary_search":
        state = _binary_search(data, selected["target"], frame)
    elif kind == "sliding_window":
        state = _window(data, frame)
    else:
        return None
    if state is None:
        return None
    return {"title": title, "frame": frame, **selected, **state}
