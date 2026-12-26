"""Offline checks of the prompt contract, without simulated model scores."""

import pytest

from scripts.ctx48_ablation import STRICT_PROMPT
from scripts.ctx49_intent import compact, instructions


@pytest.mark.parametrize("base", ["", "  原文\r\n", "问句？\t", "执行。", STRICT_PROMPT])
def test_append_only_constant_suffix(base):
    suffix = instructions("")
    assert instructions(base) == base + suffix
    assert instructions(base) == instructions(base)
    assert suffix.startswith(" ") and 0 < len(suffix.strip()) <= 180


def test_compact_policy_keeps_decision_and_reference_contract():
    from scripts.ctx49_flow import BASE

    assert len(compact().encode()) < len(BASE.encode())
    for token in ("answer", "deny", "write", "unknown", "check", "value", "refs", "JSON"):
        assert token in compact()


def test_preserve_action_and_output_contract():
    suffix = instructions(STRICT_PROMPT)[len(STRICT_PROMPT) :]
    for token in ("answer", "deny", "write", "unknown", "check", "value", "refs", "JSON"):
        assert token not in suffix
    for cue in (
        "谁来办",
        "本轮",
        "转述",
        "只问",
        "预演",
        "委托",
        "生效",
        "撤销",
        "变更",
        "重新授权",
    ):
        assert cue in suffix


@pytest.mark.parametrize("base", [None, False, 1, b"prompt", [], {}])
def test_no_implicit_conversion(base):
    with pytest.raises(TypeError):
        instructions(base)
