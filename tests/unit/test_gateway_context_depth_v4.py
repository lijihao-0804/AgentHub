"""Synthetic multi-turn checks for the gateway's local effort recommendation."""

import unittest
from dataclasses import replace

from packages.model_gateway.contracts import (
    AliyunDeepSeekRequestMode,
    ModelMessage,
    ModelRequest,
    ModelToolCall,
    ModelToolDefinition,
)
from packages.model_gateway.effort import choose_effort

_LONG = (ModelMessage("user", "推荐一种水果。"), ModelMessage("assistant", "苹果。" * 850)) * 8
_PROOF = (
    ModelMessage("user", "请严格证明这段代码在并发限制下的正确性，并给出反例。"),
    ModelMessage("assistant", "更新时持锁，读写都在同一临界区内。"),
)
_DAILY = (ModelMessage("user", "今天我们吃米饭。"), ModelMessage("assistant", "好的。"))
_STRONG = "那如果去掉锁，还能保证原子性吗？"


def _request(history: tuple[ModelMessage, ...], question: str) -> ModelRequest:
    return ModelRequest(
        messages=(*history, ModelMessage("user", question)),
        user_task_span=(0, len(question)),
    )


class GatewayContextDepthTests(unittest.TestCase):
    def _assert_light(self, previous: tuple[ModelMessage, ...], question: str) -> None:
        for prefix in ((), _LONG):
            for prior in ((), previous):
                with self.subTest(question=question, long=bool(prefix), prior=bool(prior)):
                    request = _request(prefix + prior, question)
                    self.assertIn(choose_effort(request), ("low", "off"))

    def test_weak_reference_does_not_carry_an_unrelated_proof(self):
        self._assert_light(_PROOF, "这杯水多少钱？")
        self._assert_light(_PROOF, "那如果下雨呢？")

    def test_first_person_plural_does_not_establish_a_complex_scenario(self):
        self._assert_light(_DAILY, "那必须吗？")

    def test_short_clarification_does_not_request_a_new_proof(self):
        self._assert_light(_PROOF, "这段代码是什么意思？")

    def test_changed_constraint_keeps_substantive_followup_high(self):
        for prefix in ((), _LONG):
            with self.subTest(long=bool(prefix)):
                self.assertEqual(choose_effort(_request(prefix + _PROOF, _STRONG)), "high")

    def test_explicit_modes_take_priority_over_auto_and_retry(self):
        request = _request(_LONG + _PROOF, _STRONG)
        for mode in (
            AliyunDeepSeekRequestMode.NON_THINKING,
            AliyunDeepSeekRequestMode.SELECTOR_NON_THINKING,
        ):
            for retry in (False, True):
                with self.subTest(mode=mode, retry=retry):
                    explicit = replace(request, request_mode=mode, preserve_high_effort=retry)
                    self.assertEqual(choose_effort(explicit), "default")

    def test_tool_declaration_and_completed_tool_history_disable_auto(self):
        call = ModelToolCall("lookup", {}, provider_tool_call_id="synthetic")
        exchange = (
            ModelMessage("user", "查一下库存。"),
            ModelMessage("assistant", tool_calls=(call,)),
            ModelMessage("tool", "查询完成。", tool_call_id="synthetic"),
            ModelMessage("assistant", "库存已核对。"),
        )
        request = _request(_LONG + _PROOF, _STRONG)
        declared = replace(request, tools=(ModelToolDefinition("lookup", {"type": "object"}),))
        historical = _request(_LONG + exchange + _PROOF, _STRONG)
        for name, candidate in (("declared", declared), ("historical", historical)):
            for retry in (False, True):
                with self.subTest(case=name, retry=retry):
                    self.assertEqual(
                        choose_effort(replace(candidate, preserve_high_effort=retry)), "default"
                    )
