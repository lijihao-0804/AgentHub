"""Check the actual expert projection without invoking a model or speaker."""

import json
import unittest
from contextlib import nullcontext
from unittest.mock import AsyncMock

from packages.voice import practice, runtime
from packages.voice.contracts import InterviewCue, TurnStats

_PREVIOUS = "你在仓库盘点时如何核对到货单？"


class _Captured(Exception):
    pass


class _Capture:
    def __init__(self, text):
        self.text = text

    async def recognize(self, frames, usage):
        async for _ in frames:
            pass
        return self.text

    def speaker(self, usage):
        return nullcontext()

    def generate(self, messages, *, purpose, **kwargs):
        if purpose not in ("expert", "reasoning"):
            raise AssertionError(purpose)
        raise _Captured(messages)


async def _frames():
    yield bytes(3200)


class OrdinaryVoiceTests(unittest.IsolatedAsyncioTestCase):
    async def projection(self, text):
        stats = TurnStats()
        with self.assertRaises(_Captured) as capture:
            await runtime.run_turn(
                provider=_Capture(text),
                frames=_frames(),
                emit=AsyncMock(),
                stats=stats,
                lookup=lambda _: [],
                previous=InterviewCue("project", _PREVIOUS),
            )
        return stats.interview_mode, capture.exception.args[0]

    async def test_project_to_separate_question(self):
        for text, mode in (
            ("什么是数据库事务隔离？", "answer"),
            ("请解释二叉树的层序遍历。", "answer"),
            ("不要再问项目了，直接告诉我什么是死锁。", "answer"),
            ("现在考我一道概率基础题。", "interview"),
        ):
            with self.subTest(text=text):
                actual, messages = await self.projection(text)
                self.assertEqual(actual, mode)
                self.assertNotIn(_PREVIOUS, str(messages))
                self.assertIn("question", json.loads(messages[-1]["content"]))

    async def test_related_term_keeps_project_question(self):
        _, messages = await self.projection("什么是到货单？")
        self.assertIn(_PREVIOUS, str(messages))


class PracticeTopicTests(unittest.TestCase):
    def setUp(self):
        brief = practice.Brief("仓配专员", "负责异地调拨", "mixed")
        state = practice.PracticeState(brief)
        for text, question in (
            ("请围绕项目提问。", "交接时你负责哪部分？"),
            ("我核对出库凭证。", _PREVIOUS),
        ):
            state = practice.advance(state, text, question, practice.plan(state, text))
        self.state = state

    def test_detour_excludes_brief_history_and_cue_without_consuming_exercise(self):
        for text in ("什么是数据库事务隔离？", "幂等性是什么？", "请解释二叉树的层序遍历。"):
            with self.subTest(text=text):
                step = practice.plan(self.state, text)
                self.assertEqual(step.action, "clarify")
                messages = practice.messages(self.state, text, step, [])
                packet = json.loads(messages[-1]["content"])
                self.assertEqual(packet["question"], text)
                self.assertEqual(
                    (packet["material"], packet["role"], packet["history"]), ("", "", [])
                )
                self.assertNotIn("previous_question", str(messages[1:]))
                self.assertEqual(practice.advance(self.state, text, "概念说明。", step), self.state)

    def test_clarification_and_answer_keep_context(self):
        for text in (
            "什么是到货单？",
            "你刚才的意思是让我核对哪张单吗？",
            "请解释上面那句话。",
            "第二个词是什么意思？",
            "请解释一下前者。",
            "请解释刚提到的概念。",
            "我逐件核对数量。",
        ):
            with self.subTest(text=text):
                step = practice.plan(self.state, text)
                messages = practice.messages(self.state, text, step, [])
                self.assertIn(_PREVIOUS, str(messages))
                self.assertIn("负责异地调拨", str(messages))
                self.assertIn("出库凭证", str(messages))

    def test_explicit_new_exercise_is_not_a_definition_detour(self):
        text = "现在考我一道概率基础题。"
        step = practice.plan(self.state, text)
        self.assertEqual((step.action, step.mode), ("switch", "interview"))
        messages = practice.messages(self.state, text, step, [])
        self.assertNotIn(_PREVIOUS, str(messages))
        self.assertNotIn("负责异地调拨", str(messages))

    def test_embedded_or_quoted_request_is_not_an_independent_question(self):
        for text in (
            "“什么是数据库事务隔离？”",
            "他说什么是数据库事务隔离？",
            "这里的隔离是什么意思？",
        ):
            self.assertFalse(practice.standalone_definition(text, _PREVIOUS))
