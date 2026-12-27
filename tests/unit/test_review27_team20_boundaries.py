"""Synthetic dependency and compatibility checks, without provider transport."""

import ast
from dataclasses import replace
from importlib.util import resolve_name
from pathlib import Path
from unittest.mock import Mock

import pytest

from packages.agent_runtime.context import (
    evidence_compaction,
    evidence_focus,
    evidence_gate,
    evidence_shadow,
    rag_delivery,
)
from packages.model_gateway import provider_modes, provider_policy
from packages.model_gateway.adapters.openai_compatible.providers import aliyun, deepseek, openai
from packages.model_gateway.domain_hooks.coach import learner_text
from tests.unit.test_convergence_rag_delivery import observe
from tests.unit.test_provider_policy_g4 import BEIJING, LOW, OFF, ROOT, SNAPSHOT, TEXT, Mode, route


def _imports(module):
    tree = ast.parse(Path(module.__file__).read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            yield from (alias.name for alias in node.names)
        if isinstance(node, ast.ImportFrom):
            name = resolve_name("." * node.level + (node.module or ""), module.__package__)
            yield name
            yield from (name + "." + alias.name for alias in node.names)


@pytest.mark.parametrize("module", [provider_policy, provider_modes])
def test_team20_shared_policy_never_imports_a_concrete_adapter(module):
    assert not any(name.startswith("packages.model_gateway.adapters") for name in _imports(module))


@pytest.mark.parametrize("base", [None, ROOT, ROOT + "/v1", BEIJING, "https://example.invalid/"])
def test_team20_native_and_litellm_policy_preserves_original_modes(base):
    for model in ("gpt-5.1", "o3", "deepseek-flash", SNAPSHOT, "synthetic"):
        assert provider_modes.openai_modes(model, base) == openai.openai_modes(model, base)
        assert provider_modes.flash_modes(model, base) == deepseek.flash_modes(model, base)
        assert provider_modes.beijing_modes(model, base) == aliyun.beijing_modes(model, base)
        for request in (TEXT, LOW, OFF, replace(LOW, response_schema={"type": "object"})):
            assert provider_modes.flash_text_options(model, base, request) == (
                deepseek.flash_text_options(model, base, request)
            )


def test_team20_legacy_route_opt_in_is_unchanged():
    for enabled in (False, True):
        profile, _ = route({"aliyun_deepseek_non_thinking": enabled}, model=SNAPSHOT)
        for mode in (Mode.SELECTOR_NON_THINKING, Mode.NON_THINKING):
            args = (profile, "openai-compatible", BEIJING, mode)
            assert provider_modes.aliyun_options(*args) == aliyun.aliyun_options(*args)


def test_team20_legacy_wrapper_stripping_preserves_user_paragraphs():
    question = "第一段\n\n第二段"
    assert learner_text("学习者本轮请求：\r\n" + question + "\n\n要求简答") == question
    assert learner_text("本轮问题：" + question + "\n\n首行只写一个完整标记") == question
    assert learner_text(question + "\n\n要求简答") == question + "\n\n要求简答"


def test_team20_real_delivery_reaches_four_evidence_modules_without_offline_ranking(monkeypatch):
    for module, function in (
        (evidence_compaction, "select_events"),
        (evidence_focus, "choose"),
        (evidence_focus, "select_events"),
    ):
        monkeypatch.setattr(module, function, Mock(side_effect=AssertionError("offline selector")))
    calls = []
    for module, function in (
        (rag_delivery, "shadow"),
        (evidence_shadow, "decide"),
        (evidence_gate, "resolve"),
        (evidence_gate, "assess"),
    ):
        original = getattr(module, function)
        calls.append(Mock(wraps=original))
        monkeypatch.setattr(module, function, calls[-1])
    assert observe()["rag_delivery"]["supported"] == 1
    assert observe(denied=True) == {}
    for call in calls:
        call.assert_called_once()
    evidence_focus.choose.assert_not_called()
    evidence_focus.select_events.assert_not_called()
    evidence_compaction.select_events.assert_not_called()


def test_team20_offline_focus_and_compaction_agree_on_protected_history():
    events = [
        {"kind": kind, "text": f"X{index}"}
        for index, kind in enumerate(("user", "policy", "state"))
    ] + [{"kind": "tool", "text": "AB21"}, {"kind": "tool", "text": "CD33"}]
    selected = evidence_focus.choose(
        events, target="AB21", question="AB21", fits=lambda rows: len(rows) <= 3
    )
    assert selected == events[:3]
    assert len(events) == 5
