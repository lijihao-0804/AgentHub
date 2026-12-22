"""Interactive rendering and action proposals remain separate wire capabilities."""

import pytest
from pydantic import ValidationError

from apps.api.coach_input import CoachTurn
from apps.api.coach_intent import parse_command
from apps.api.coach_proposal import ProposalRequest
from packages.core.errors.exceptions import AgentHubError

TOKEN = "6" * 32
COMMANDS = (
    "把第146题加入明日学习计划",
    "将第146题标记为薄弱",
    "清除第146题的标记",
    "将每日学习目标设置为3轮",
    "同步LeetCode",
    "完整同步LeetCode",
)


@pytest.mark.parametrize("command", COMMANDS)
@pytest.mark.parametrize("mode", [{}, {"study_mode": "hint", "teaching_step": "demo"}])
def test_render_request_cannot_be_replayed_as_a_proposal(command, mode):
    raw = {"input_text": command, "client_token": TOKEN}
    assert parse_command(ProposalRequest(**raw).input_text)
    turn = CoachTurn(**raw, presentation="interactive-v1", **mode)
    with pytest.raises(ValidationError) as exc:
        ProposalRequest.model_validate_json(turn.model_dump_json(exclude_unset=True))
    assert any(
        e["loc"] == ("presentation",) and e["type"] == "extra_forbidden" for e in exc.value.errors()
    )


@pytest.mark.parametrize("command", COMMANDS)
@pytest.mark.parametrize(
    "frame",
    [
        "不要{}，只用动画讲原理。",
        "请解释「{}」的含义。",
        "画出流程。\n> {}",
        "示例中写着：\n```text\n{}\n```",
        "[[ui:none]]\n{}",
        '[[ui:{{"v":1,"blocks":[{{"type":"animation","problem_id":146}}]}}]]\n{}',
    ],
)
def test_quoted_or_rendered_command_is_never_a_standalone_action(frame, command):
    text = frame.format(command)
    turn = CoachTurn(input_text=text, client_token=TOKEN, presentation="interactive-v1")
    assert turn.input_text == text
    assert turn.learning_context is None
    with pytest.raises(AgentHubError) as exc:
        parse_command(turn.input_text)
    assert (exc.value.status_code, exc.value.code) == (422, "COACH_ACTION_UNSUPPORTED")
