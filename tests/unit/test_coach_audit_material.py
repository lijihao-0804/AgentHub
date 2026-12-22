"""Synthetic wire-to-budget regressions for Coach evidence."""

import json
from uuid import uuid4

import pytest
from pydantic import ValidationError

from apps.api.coach_input import CoachTurn
from apps.api.coach_material import contains_full_source, render_material
from packages.agent_runtime.runtime_graph_inference import _persistent_messages
from packages.agent_runtime.turn_material import TurnMaterial, bind_turn_material
from packages.core.errors.exceptions import AgentHubError
from packages.model_gateway.contracts import ModelMessage
from tests.unit.test_coach_grant import NOW
from tests.unit.test_coach_material_isolation import _turn
from tests.unit.test_coach_profile_turn import PROFILE, QUESTION, _envelope
from tests.unit.test_coach_v1_material import BASE, route

__all__ = ["route"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "text",
    [
        'api_key: str = "synthetic-example"',
        'token: str = "synthetic-example"',
        "`api_key`: `synthetic-example`",
        "密码：`synthetic-example`",
        "const apiKey = `synthetic-example`",
    ],
)
async def test_secret_in_user_sources_stops_before_reservation(route, text):
    for fields in (
        {"input_text": text},
        {"study_mode": "code", "practice_snapshot": text},
        {"page_context": {"selected_text": text}},
    ):
        with pytest.raises(AgentHubError) as error:
            await route.send(**fields)
        assert error.value.code == "COACH_PRIVATE_INPUT"
        assert "synthetic-example" not in str(error.value)
    route.reserve.assert_not_awaited()
    route.submit.assert_not_awaited()


@pytest.mark.asyncio
async def test_typed_lookup_without_literal_keeps_code_intact(route):
    source = 'api_key: str = os.getenv("API_KEY")\ntoken: str = next_word'
    await route.send(study_mode="code", practice_snapshot=source)
    assert contains_full_source(route.submit.await_args.kwargs["material_text"], source)


@pytest.mark.parametrize(
    "text",
    [
        "源文件，/home/demo/main.py",
        r"例子：『C:\Users\demo\solve.py』",
        "我的user_id=42",
    ],
)
def test_page_private_reference_with_chinese_punctuation(text):
    with pytest.raises(ValidationError):
        CoachTurn(**BASE, page_context={"selected_text": text})
    turn = CoachTurn(**BASE, study_mode="code", practice_snapshot=text)
    assert contains_full_source(render_material(turn.evidence()), text)


@pytest.mark.asyncio
async def test_signed_correction_is_current_only_and_expires_before_reservation(route):
    corrected = PROFILE | {"independent": 2, "assisted": 1}
    expired = _envelope(route, profile=corrected, issued_at=NOW - 60, expires_at=NOW)
    with pytest.raises(AgentHubError) as error:
        await route.send(input_text=QUESTION, learning_context=expired)
    assert error.value.status_code == 403
    route.reserve.assert_not_awaited()
    route.submit.assert_not_awaited()

    grant = _envelope(route, profile=corrected)
    await route.send(input_text=QUESTION, learning_context=grant)
    request = route.submit.await_args.kwargs
    material = TurnMaterial(uuid4(), request["material_text"], request["model_task"])
    graph, state = _turn(material)
    state["messages"][-1] = ModelMessage("user", QUESTION)
    old = [ModelMessage("user", "上次的情况？"), ModelMessage("assistant", "旧回复：辅助2题")]
    state["messages"][2:2] = old
    state["history_message_count"] = len(old)
    with bind_turn_material(material):
        admitted = graph._admit_context(state)
        assert _persistent_messages(state, admitted) == state["messages"]
    assert admitted.messages[2:4] == tuple(old)
    current = admitted.messages[-1].content
    assert "旧回复：辅助2题" not in current and grant["signature"] not in current
    assert json.loads(current.splitlines()[-2]) == {"learning_facts": {"profile": corrected}}
    assert "当日通过的不同题数" in current and "不能据此判断日目标是否完成" in current
    assert "最近一次" in current and "未通过次数" in current


def test_clipped_code_and_page_are_absent_from_next_admission():
    code = 'print("first-marker")\n' + "\\" * 7900 + "#last-marker"
    turn = CoachTurn(
        **BASE,
        study_mode="code",
        practice_snapshot=code,
        presentation="code-v1",
        page_context={"selected_text": "page-marker"},
    )
    text = render_material(turn.evidence())
    assert not contains_full_source(text, code)
    material = TurnMaterial(uuid4(), text)
    graph, state = _turn(material)
    state["messages"][-1] = ModelMessage("user", turn.input_text)
    with bind_turn_material(material):
        admitted = graph._admit_context(state)
        restored = _persistent_messages(state, admitted)
    state["messages"] = [
        *restored,
        ModelMessage("assistant", "请重附"),
        ModelMessage("user", "继续"),
    ]
    state["history_message_count"] = 2
    graph.run.id = uuid4()
    followup = graph._admit_context(state)
    for marker in ("first-marker", "last-marker", "page-marker"):
        assert marker in admitted.messages[-1].content
        assert all(marker not in (m.content or "") for m in followup.messages)
