"""The navigation draft must never acquire authority through model text."""

import json

import pytest

from apps.api.coach_plan import clarify, proposal, validate_goal
from packages.core.errors.exceptions import AgentHubError


def _interview(**changes):
    data = dict(action="interview", role="C++ 工程师", style="project", source=None)
    return json.dumps({**data, **changes}, ensure_ascii=False)


def test_role_and_style_are_draft_only_and_role_is_bound_to_this_turn():
    plan = proposal(_interview(), "请针对 C++ 工程师深挖项目")
    assert (plan.action, plan.role, plan.style, plan.source) == (
        "interview",
        "C++ 工程师",
        "project",
        None,
    )
    assert proposal(_interview(), "来个 Java 面试") == clarify()


@pytest.mark.parametrize(
    "value",
    [
        _interview(role="C++ 工程师 "),
        _interview(action="chat"),
        _interview(source="library"),
        _interview(role="C++ 工程师", execute=True),
        _interview(style="other"),
        _interview(role="工程师/abc#"),
        _interview(role=None, workspace="x"),
        _interview()[:-1] + ', "action":"interview"}',
        _interview() + "附言",
        _interview()[:-1],
        " " * 513,
    ],
)
def test_untrusted_or_ambiguous_output_never_navigates(value):
    assert proposal(value, "请针对 C++ 工程师 深挖项目") == clarify()


@pytest.mark.parametrize(
    "text",
    [
        "",
        "a\u200bb",
        "a\rb",
        "a\nb",
        "a\u2028b",
        "a\u2029b",
        "abc＠domain",
        "指向 https：//example.org",
        "a" * 241,
        " 目标",
        "㍿" * 62,
    ],
)
def test_goal_validation_rejects_before_model(text):
    with pytest.raises(AgentHubError):
        validate_goal(text)
