"""Exercise Coach HTTP to the gateway boundary. No generated answer is graded."""

import json
from uuid import uuid4

import pytest

from tests.integration.test_coach_code import _open, _submit
from tests.integration.test_coach_learning import FACTS, MARKERS, _body, _signed
from tests.integration.test_coach_publish import (
    TEST_DATABASE_URL,
    classroom,
    db_factory,
    migrated_database,
)

__all__ = ["db_factory", "migrated_database"]
pytestmark = [
    pytest.mark.integration,
    pytest.mark.asyncio,
    pytest.mark.skipif(not TEST_DATABASE_URL, reason="isolated PostgreSQL required"),
]

_MARK = "以下为核对资料"
_JAVA = "请解释 Java 中 volatile 为什么不能保证 i++ 的原子性？"
_FACT = (
    "Java 中对 volatile 变量的写先行发生于随后对它的读，"
    "保证相应的可见性和有序性。i++ 包含读、改、写，仍需加锁或用 "
    "AtomicInteger 保证整体原子性。"
)


def _question(text):
    return {"input_text": text, "client_token": uuid4().hex, "presentation": "interactive-v1"}


async def _dispatch(client, owner, path, model, body):
    count = len(model.requests)
    receipt = await _submit(client, owner, path, body)
    assert len(model.requests) == count + 1
    messages = model.requests[-1].messages
    assert messages[-1].role == "user"
    assert messages[-1].content.count(body["input_text"]) == 1
    assert all(_MARK not in (m.content or "") for m in messages[:-1])
    return receipt, messages


def _note(messages):
    task = messages[-1].content
    assert task.count(_MARK) == 1
    return task.split(_MARK)[1].splitlines()[0]


async def test_public_fact_is_turn_local_and_separate_from_signed_records(db_factory, monkeypatch):
    client, owner, model = await classroom(db_factory, monkeypatch)
    async with client:
        other, _ = await _open(client, owner)
        model.answer = "OtherSessionReplyCanary"
        await _dispatch(client, owner, other, model, _question("OtherSessionQuestionCanary"))
        model.answer = "已收到本轮问题。"
        path, _ = await _open(client, owner)
        token = uuid4().hex
        grant = _signed(owner, path, token)
        learning = _body(token, grant)
        _, private = await _dispatch(client, owner, path, model, learning)
        text = private[-1].content
        material, _ = json.JSONDecoder().raw_decode(text[text.index("{") :])
        assert material == {"page_context": learning["page_context"], "learning_facts": FACTS}
        assert _MARK not in text and _FACT not in text

        question = _question(_JAVA)
        receipt, messages = await _dispatch(client, owner, path, model, question)
        note = _note(messages)
        assert json.loads(note[note.index("[") :]) == [_FACT]
        assert "https://" not in note and "java.volatile" not in note
        assert await _submit(client, owner, path, question) == receipt
        assert len(model.requests) == 3
        _, unrelated = await _dispatch(
            client, owner, path, model, _question("帮我写一句生日祝福。")
        )
        excluded = (*MARKERS, "learning_facts", "OtherSession", grant["signature"], token)
        assert not any(
            marker in (message.content or "")
            for message in (*messages, *unrelated)
            for marker in excluded
        )
        assert all(_MARK not in m.content and _FACT not in m.content for m in unrelated)


async def test_same_technical_question_with_private_material_cannot_select_public_evidence(
    db_factory, monkeypatch
):
    client, owner, model = await classroom(db_factory, monkeypatch)
    async with client:
        path, _ = await _open(client, owner)
        token = uuid4().hex
        grant = _signed(owner, path, token)
        # Identical question without a renderer. Only the presence of private
        # material changes, so an unrelated prompt cannot explain abstention.
        for private in (
            {"learning_context": grant},
            {"page_context": {"problem_id": 146, "selected_text": "SelectionCanary"}},
            {},
        ):
            body = {"input_text": _JAVA, "client_token": token, **private}
            _, messages = await _dispatch(client, owner, path, model, body)
            task = messages[-1].content
            if private:
                assert _MARK not in task and _FACT not in task
                material, _ = json.JSONDecoder().raw_decode(task[task.index("{") :])
                expected = {"learning_facts": FACTS} if "learning_context" in private else private
                assert material == expected
            else:
                assert json.loads(_note(messages).split("：", 1)[1]) == [_FACT]
                assert not any(
                    marker in (m.content or "")
                    for marker in (*MARKERS, "learning_facts", "SelectionCanary")
                    for m in messages
                )
            token = uuid4().hex


@pytest.mark.parametrize(
    ("question", "checks"),
    [
        ("请计算 (7.5 - 2) / 3", ("11/6",)),
        ("(18+6)÷3 > 7", ("左式结果为 8", "右式结果为 7", "比较成立")),
        ("(18+6)÷3 < 7", ("左式结果为 8", "右式结果为 7", "比较不成立")),
        ("2.5小时等于多少分钟？", ("结果为 150 分钟",)),
        ("16 Mbps × 3 秒等于多少 MB？", ("1 B = 8 bit", "结果为 6 MB")),
        ("已知 A < B，B < C，能否推出 A < C？", ("必有A<C",)),
        ("已知 A < B，A < C，能否推出 B < C？", ("A<B<C", "A<C<B", "不能确定")),
    ],
    ids=[
        "exact",
        "multi-true",
        "multi-false",
        "hours-to-minutes",
        "rate",
        "transitive",
        "underdetermined",
    ],
)
async def test_checked_quantities_reach_gateway(db_factory, monkeypatch, question, checks):
    client, owner, model = await classroom(db_factory, monkeypatch)
    async with client:
        path, _ = await _open(client, owner)
        _, messages = await _dispatch(client, owner, path, model, _question(question))
        note = _note(messages)
        assert all(check in note for check in checks)


@pytest.mark.parametrize(
    "text",
    [
        "把“(18+6)÷3 > 7”原样写到标题中。",
        "2.5小时等于多少千克？",
        "请计算 (18+6)÷0 > 7",
        "帮我润色这句话：“Java 的 volatile 为什么不能保证原子性？”",
    ],
    ids=["quoted-relation", "incompatible-units", "zero-divisor", "quoted-technical"],
)
async def test_incidental_or_invalid_claim_does_not_get_a_fact(db_factory, monkeypatch, text):
    client, owner, model = await classroom(db_factory, monkeypatch)
    async with client:
        path, _ = await _open(client, owner)
        _, messages = await _dispatch(client, owner, path, model, _question(text))
        assert _MARK not in messages[-1].content and _FACT not in messages[-1].content
