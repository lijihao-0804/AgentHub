"""Deterministic Coach v1 proposals from a single explicit user command."""

import re

from packages.core.errors.exceptions import AgentHubError

_MARKS = {"已掌握": "mastered", "复习中": "reviewing", "薄弱": "weak", "清除标记": "clear"}
_PROBLEM = r"([1-9][0-9]{0,7}|100000000)"
_PIN = re.compile(rf"[把将]第{_PROBLEM}题加入明日学习计划")
_MARK = re.compile(rf"[把将]第{_PROBLEM}题标记为(已掌握|复习中|薄弱|清除标记)")
_CLEAR = re.compile(rf"清除第{_PROBLEM}题的?标记")
_GOAL = re.compile(r"[把将]每日学习目标设置为([1-9]|[1-4][0-9]|50)轮")


def parse_command(input_text: str) -> tuple[str, dict]:
    # Match the original text intact, including any whitespace or quote delimiters.
    if isinstance(input_text, str) and 1 <= len(input_text) <= 300:
        if match := _PIN.fullmatch(input_text):
            return "pin_problem_for_tomorrow", {"problem_id": int(match[1])}
        if match := _MARK.fullmatch(input_text):
            return "mark_problem", {"problem_id": int(match[1]), "mark": _MARKS[match[2]]}
        if match := _CLEAR.fullmatch(input_text):
            return "mark_problem", {"problem_id": int(match[1]), "mark": "clear"}
        if match := _GOAL.fullmatch(input_text):
            return "set_daily_goal", {"rounds": int(match[1])}
        if input_text in ("同步LeetCode", "完整同步LeetCode"):
            return "sync_leetcode", {"full": input_text == "完整同步LeetCode"}
    raise AgentHubError("COACH_ACTION_UNSUPPORTED", "Unsupported Coach action.", 422)
