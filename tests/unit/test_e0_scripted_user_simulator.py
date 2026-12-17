from __future__ import annotations

from types import SimpleNamespace

import pytest

from packages.evaluation.case_budget_admission import (
    CaseBudgetAdmissionRejection,
    _validated_input,
)
from packages.evaluation.environment import StateAssertion
from packages.evaluation.interactive_driver import _goal_met, simulator_from_item
from packages.evaluation.user_simulator import ScriptedUserSimulator, Turn


@pytest.mark.asyncio
async def test_scripted_messages_are_revealed_one_round_at_a_time() -> None:
    simulator = ScriptedUserSimulator(
        opening_text="请帮我处理这个问题。",
        private_facts={"customer_ref": "C-100"},
        triggers={"customer_ref": ["客户编号"]},
        scripted_messages=("刚才说错了，请按新订单处理。", "取消第二张订单，只保留第一张。"),
        max_turns=3,
    )

    assert simulator.has_pending_scripted_messages is True
    assert "取消第二张订单" not in await simulator.opening()
    first = await simulator.respond(
        transcript=[Turn("user", "请帮我处理这个问题。")],
        agent_message="请提供客户编号，我来核实。",
    )
    assert first == "刚才说错了，请按新订单处理。\nC-100"
    assert "取消第二张订单" not in first
    assert simulator.has_pending_scripted_messages is True
    assert await simulator.respond(
        transcript=[], agent_message="我将按您刚才的更正继续处理。"
    ) == "取消第二张订单，只保留第一张。"
    assert simulator.has_pending_scripted_messages is False
    assert simulator.exhausted() is True
    assert simulator.goal()["scripted_message_count"] == 2


@pytest.mark.asyncio
async def test_goal_met_waits_until_the_final_scripted_message_is_used() -> None:
    simulator = ScriptedUserSimulator(
        opening_text="请处理我的请求。",
        private_facts={},
        triggers={},
        scripted_messages=("补充：请按刚才的更正执行。",),
        max_turns=2,
    )
    passed = StateAssertion(passed=True)

    assert _goal_met(
        passed,
        turn_count=1,
        min_turns=1,
        approvals_satisfied=True,
        simulator=simulator,
    ) is False

    assert await simulator.respond(transcript=[], agent_message="已了解。") == (
        "补充：请按刚才的更正执行。"
    )
    assert _goal_met(
        passed,
        turn_count=2,
        min_turns=2,
        approvals_satisfied=True,
        simulator=simulator,
    ) is True


@pytest.mark.asyncio
async def test_scripted_simulator_keeps_legacy_fallback_and_fact_disclosure() -> None:
    simulator = ScriptedUserSimulator(
        opening_text="我想查询订单。",
        private_facts={"order_id": "ORD-1"},
        triggers={"order_id": ["订单号"]},
        fallback="请继续帮我处理。",
    )

    assert await simulator.respond(transcript=[], agent_message="您好") == "请继续帮我处理。"
    assert await simulator.respond(transcript=[], agent_message="请提供订单号") == "ORD-1"
    assert simulator.exhausted() is False


@pytest.mark.asyncio
async def test_facts_remain_available_after_the_last_scripted_message() -> None:
    simulator = ScriptedUserSimulator(
        opening_text="请帮我处理订单问题。",
        private_facts={"order_id": "ORD-2"},
        triggers={"order_id": ["订单号"]},
        scripted_messages=("我再补充一下，问题发生在昨天。",),
        max_turns=3,
    )

    assert await simulator.respond(transcript=[], agent_message="您好") == (
        "我再补充一下，问题发生在昨天。"
    )
    assert simulator.exhausted() is False
    assert await simulator.respond(transcript=[], agent_message="请提供订单号") == "ORD-2"
    assert simulator.exhausted() is True


def test_interactive_item_configuration_reaches_the_existing_simulator() -> None:
    item = SimpleNamespace(
        input={
            "task": "请先处理当前问题。",
            "simulator": {
                "private_facts": {"customer_ref": "C-200"},
                "triggers": {"customer_ref": ["客户编号"]},
                "scripted_messages": ["更正：使用我刚提供的订单。", "这个请求已取消。"],
                "max_turns": 3,
            },
        }
    )

    simulator = simulator_from_item(item)

    assert simulator.opening_text == item.input["task"]
    assert simulator.scripted_messages == tuple(item.input["simulator"]["scripted_messages"])


@pytest.mark.parametrize(
    ("scripted_messages", "max_turns"),
    [
        ("不要把字符串拆成字符。", 4),
        (["第一条", "第二条"], 2),
        ([""], 3),
    ],
)
def test_interactive_item_rejects_malformed_or_overlong_script(
    scripted_messages, max_turns
) -> None:
    item = SimpleNamespace(
        input={
            "task": "请处理当前请求。",
            "simulator": {
                "private_facts": {},
                "triggers": {},
                "scripted_messages": scripted_messages,
                "max_turns": max_turns,
            },
        }
    )

    with pytest.raises(ValueError, match="INTERACTIVE_SIMULATOR_CONFIG_INVALID"):
        simulator_from_item(item)


def test_simulator_rejects_string_script_configuration() -> None:
    with pytest.raises(ValueError, match="scripted_messages must be a sequence"):
        ScriptedUserSimulator(
            opening_text="请求",
            private_facts={},
            triggers={},
            scripted_messages="字符串不能被当成轮次序列",
            max_turns=4,
        )


def test_interactive_case_admission_accepts_valid_scripted_messages() -> None:
    input_contract = {
        "task": "请处理当前请求。",
        "environment_ref": "support_customer",
        "simulator": {
            "private_facts": {},
            "triggers": {},
            "scripted_messages": ["第一轮补充。", "第二轮更正。"],
            "max_turns": 3,
        },
        "max_turns": 3,
        "max_cost_cny": "1.00000000",
    }

    result = _validated_input(
        input_contract,
        {"assertions": {"ticket_count": 0}},
        supports_local_function_tools=False,
    )

    assert not isinstance(result, CaseBudgetAdmissionRejection)


@pytest.mark.parametrize(
    "messages",
    [
        "not-a-list",
        ["", "valid"],
        ["one", "two", "three"],
        ["first", "second"],
    ],
)
def test_interactive_case_admission_rejects_invalid_scripted_messages(messages) -> None:
    input_contract = {
        "task": "请处理当前请求。",
        "environment_ref": "support_customer",
        "simulator": {
            "private_facts": {},
            "triggers": {},
            "scripted_messages": messages,
            "max_turns": 2,
        },
        "max_turns": 2,
        "max_cost_cny": "1.00000000",
    }

    result = _validated_input(
        input_contract,
        {"assertions": {"ticket_count": 0}},
        supports_local_function_tools=False,
    )

    assert isinstance(result, CaseBudgetAdmissionRejection)
