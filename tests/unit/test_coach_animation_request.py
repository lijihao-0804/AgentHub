"""Regression for named players and ambiguous animation follow-ups."""

from apps.api.coach_input import CoachTurn
from apps.api.coach_presentation import plan_presentation


def task(text):
    turn = CoachTurn(input_text=text, client_token="a" * 32, presentation="interactive-v1")
    return plan_presentation(turn).model_task


def test_named_player_does_not_prime_the_model_with_an_unrelated_animation():
    prompt = task("演示一下两数之和怎么做的")
    assert '"type":"animation","problem_id":1}' in prompt
    assert '"problem_id":146' not in prompt
    assert "先查" in prompt
    assert "网页源码" in prompt


def test_followup_never_supplies_a_default_exercise_id():
    prompt = task("使用动画演示")
    assert '"problem_id":' not in prompt
    assert "最近明确指定" in prompt
    assert "先澄清" in prompt


def test_custom_input_does_not_prime_a_preset_answer():
    prompt = task("用 [10,-7,3]、目标3演示两数之和")
    assert '"problem_id":' not in prompt and "禁止固定动画" in prompt
