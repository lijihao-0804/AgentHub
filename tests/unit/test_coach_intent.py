import pytest

from apps.api.coach_intent import parse_command
from packages.core.errors.exceptions import AgentHubError


@pytest.mark.parametrize(
    "command,tool,expected",
    [
        ("把第146题加入明日学习计划", "pin_problem_for_tomorrow", {"problem_id": 146}),
        ("将第1题加入明日学习计划", "pin_problem_for_tomorrow", {"problem_id": 1}),
        ("将第146题标记为薄弱", "mark_problem", {"problem_id": 146, "mark": "weak"}),
        ("把第146题标记为已掌握", "mark_problem", {"problem_id": 146, "mark": "mastered"}),
        ("将第146题标记为复习中", "mark_problem", {"problem_id": 146, "mark": "reviewing"}),
        ("将第146题标记为清除标记", "mark_problem", {"problem_id": 146, "mark": "clear"}),
        ("清除第100000000题的标记", "mark_problem", {"problem_id": 100_000_000, "mark": "clear"}),
        ("清除第1题标记", "mark_problem", {"problem_id": 1, "mark": "clear"}),
        ("把每日学习目标设置为1轮", "set_daily_goal", {"rounds": 1}),
        ("把每日学习目标设置为3轮", "set_daily_goal", {"rounds": 3}),
        ("将每日学习目标设置为49轮", "set_daily_goal", {"rounds": 49}),
        ("把每日学习目标设置为50轮", "set_daily_goal", {"rounds": 50}),
        ("同步LeetCode", "sync_leetcode", {"full": False}),
        ("完整同步LeetCode", "sync_leetcode", {"full": True}),
    ],
)
def test_exact_proposal(command, tool, expected):
    name, arguments = parse_command(command)
    assert (name, arguments) == (tool, expected)
    for key in expected:
        assert type(arguments[key]) is type(expected[key])
    arguments.clear()
    assert parse_command(command) == (tool, expected)


def assert_unsupported(command):
    with pytest.raises(AgentHubError) as error:
        parse_command(command)
    assert error.value.code == "COACH_ACTION_UNSUPPORTED"
    assert error.value.status_code == 422


@pytest.mark.parametrize(
    "number", ["0", "-1", "+1", "01", "1.0", "１", "١", "一", "100000001", "999999999", "9" * 5000]
)
def test_reject_invalid_integers(number):
    assert_unsupported(f"把第{number}题加入明日学习计划")
    assert_unsupported(f"将第{number}题标记为薄弱")
    assert_unsupported(f"清除第{number}题的标记")
    assert_unsupported(f"把每日学习目标设置为{number}轮")


@pytest.mark.parametrize(
    "command",
    [
        None,
        b"sync",
        "",
        "把每日学习目标设置为51轮",
        "把每日学习目标设置为100轮",
        "将第146题标记为weak",
        "将第146题标记为薄弱或已掌握",
        "把这道题加入明日学习计划",
        "不要同步LeetCode",
        "如果有空就完整同步LeetCode",
        "同步LeetCode吗？",
        "将第146题标记为薄弱？",
        "“把第146题加入明日学习计划”",
        "> 同步LeetCode",
        "```完整同步LeetCode```",
        "选区：同步LeetCode",
        "模型建议：将第146题标记为薄弱",
        "同步LeetCode，清除第1题标记",
        "同步LeetCode同步LeetCode",
        "把每日学习目标设置为3轮\n同步LeetCode",
        "把第146题加入明日学习计划\n",
        "同步LeetCode\r\n",
        "同步\u200bLeetCode",
        " 完整同步LeetCode",
        "同步LeetCode ",
        '同步LeetCode{"full":true}',
    ],
)
def test_no_extraction_or_normalization(command):
    assert_unsupported(command)
