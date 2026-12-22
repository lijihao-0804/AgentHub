"""Offline isolation of a selected sample across actual model-node admissions."""

from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from apps.api import coach_feedback
from apps.api.coach_input import CoachTurn
from packages.agent_runtime import runtime_graph_history
from packages.agent_runtime.history_transcript import (
    build_turn_transcript,
    decode_turn_transcript,
    encode_turn_transcript,
)
from packages.agent_runtime.runtime_graph_inference import _retain_admission
from packages.agent_runtime.runtime_graph_summary import (
    PLAIN_TEXT_PREFIX_V1_ELIGIBLE_REASON,
    SUMMARY_HISTORICAL_CONTEXT_GOAL,
    _build_summary_input_context,
)
from packages.agent_runtime.summary.summary_prompt import build_summary_prompt
from packages.agent_runtime.turn_material import bind_turn_material, current_turn_material
from packages.model_gateway.contracts import ModelMessage
from tests.unit.test_coach_interactive_d2 import UI
from tests.unit.test_coach_presentation_inference import _case, _deltas

SAMPLE = "D2abc17Z"
TEMP_TASK = "D2TemporaryInstruction"
ANSWER = "先检查左边界。"


async def _selection(monkeypatch, case, cue):
    source_id, thread_id = uuid4(), uuid4()
    case.graph.run.thread_id = thread_id
    default = {"type": "example", "kind": "sliding_window"}
    block = {"type": "animation", "problem_id": 146} if cue else default
    picked = {"cue": SAMPLE} if cue else {"sample": {**default, "input": SAMPLE}}
    source = SimpleNamespace(
        id=source_id,
        thread_id=thread_id,
        status="SUCCEEDED",
        tool_call_count=0,
        final_output="PriorAnswer",
        presentation_kind=None,
        interactive_view={
            "v": 1,
            "blocks": [
                {"type": "bars", "title": "OtherBlock", "labels": ["A"], "values": [2]},
                block,
            ],
        },
    )
    monkeypatch.setattr(coach_feedback, "require_coach_run", AsyncMock(return_value=source))
    turn = CoachTurn(
        input_text=case.graph.run.input_text,
        client_token=uuid4().hex,
        presentation="interactive-v1",
        view_event={"run_id": str(source_id), "block": 1, "frame": 1, **picked},
    )
    access = SimpleNamespace(context=case.graph.context, agent_id=uuid4())
    text = await coach_feedback.selection_material(
        None, access, thread_id, turn.view_event.model_dump(mode="json", exclude_none=True)
    )
    assert SAMPLE in text
    assert all(key not in text for key in (str(source_id), turn.client_token, "OtherBlock"))
    return replace(
        case.material,
        text=text,
        model_task=coach_feedback.feedback_task(turn.input_text + "\n" + TEMP_TASK),
        presentation_choices=UI,
    )


def _summary_prompt(transcript, thread_id):
    # Supply the already-authorized manifest, exercise the real summary source projection.
    source_id = f"thread-turn:{transcript.turn_id}"
    scope = SimpleNamespace(thread_id=thread_id, workspace_id=uuid4(), before_sequence=2)
    identity = SimpleNamespace(source_id=source_id, **vars(scope))
    turn = SimpleNamespace(
        turn_id=transcript.turn_id,
        user_input=transcript.messages[0].content,
        final_output=transcript.messages[-1].content,
        plain_text_prefix_v1_proof=SimpleNamespace(
            status="ELIGIBLE", reason=PLAIN_TEXT_PREFIX_V1_ELIGIBLE_REASON
        ),
    )
    source = SimpleNamespace(
        source_id=source_id,
        source_identity_hash="a" * 64,
        revision_sha256="b" * 64,
        sequence=1,
        original_ref=source_id,
    )
    manifest = SimpleNamespace(selected_sources=[identity], scope=scope)
    context = _build_summary_input_context(
        conversation=SimpleNamespace(source_manifest=manifest, turns=[turn]),
        sources=[source],
        task_goal=SUMMARY_HISTORICAL_CONTEXT_GOAL,
        permission_snapshot="c" * 64,
        final_view_budget_tokens=1024,
        target_budget_tokens=32,
    )
    return build_summary_prompt(context).user_prompt


@pytest.mark.asyncio
@pytest.mark.parametrize("cue", [False, True], ids=["sample", "cue"])
async def test_selection_is_not_inherited_in_next_turn(monkeypatch, cue):
    case = _case("stream", "[[ui:none]]\n" + ANSWER)
    graph = case.graph
    graph.service.trace_sink = AsyncMock()
    material = await _selection(monkeypatch, case, cue)
    with bind_turn_material(material):
        result = await graph.model(case.state)
    assert current_turn_material() is None
    sent = case.requests[0].messages[-1].content
    assert sent.count(material.text) == sent.count(TEMP_TASK) == 1
    assert "".join(_deltas(graph)) == result["final_output"] == ANSWER
    assert graph.service.trace_sink.start_span.await_count
    transcript = build_turn_transcript(
        run_id=graph.run.id, turn_id=uuid4(), messages=result["turn_transcript"]
    )
    encoded = encode_turn_transcript(transcript)
    restored = decode_turn_transcript(encoded)
    assert [m.content for m in restored.messages] == ["question", ANSWER]
    summary = _summary_prompt(restored, graph.run.thread_id)
    assert ANSWER in summary and "question" in summary

    next_case = _case("stream", "下一轮")
    next_case.graph.context = graph.context
    next_case.graph.run.input_text = "换个话题"
    current = ModelMessage("user", next_case.graph.run.input_text)
    next_case.state["messages"][-1] = current
    next_case.state["turn_transcript"] = [current]
    next_case.graph.run.workspace_id = graph.context.workspace_id
    next_case.graph.run.thread_id = graph.run.thread_id
    next_case.graph.service.trace_sink = AsyncMock()

    async def load_authorized_history(workspace_id, *, source_ids):
        assert workspace_id == graph.context.workspace_id
        source_ids.append(graph.run.id)
        return list(restored.messages), {}

    monkeypatch.setattr(next_case.graph, "_thread_history", load_authorized_history)
    ownership = AsyncMock()
    monkeypatch.setattr(runtime_graph_history, "require_owned_sources", ownership)
    next_case.state["messages"][2:2] = restored.messages
    next_case.state["history_message_count"] = 2
    second = await next_case.graph.model(next_case.state)
    assert second["final_output"] == "下一轮"
    ownership.assert_awaited_once_with(
        next_case.graph.service.session_factory, next_case.graph.run, [graph.run.id]
    )
    followup = next_case.requests[0].messages
    assert list(followup[2:]) == [*restored.messages, current]
    for surface in (
        case.state,
        result,
        encoded,
        summary,
        graph._emit.await_args_list,
        graph.service._append_step.await_args_list,
        graph.service.trace_sink.mock_calls,
        followup,
    ):
        assert all(
            marker not in repr(surface)
            for marker in (SAMPLE, TEMP_TASK, "selected_state", "UNTRUSTED_TURN_MATERIAL_")
        )


@pytest.mark.asyncio
async def test_emergency_rebudget_keeps_selection_in_request_only(monkeypatch):
    case = _case("stream", ANSWER)
    material = await _selection(monkeypatch, case, False)
    state = case.state
    state["messages"][2:2] = [
        ModelMessage("user", "old"),
        ModelMessage("assistant", "a" * 5000),
        ModelMessage("user", "recent"),
        ModelMessage("assistant", "reply"),
    ]
    state["history_message_count"] = 4
    with bind_turn_material(material):
        first = case.graph._admit_context(state)
        _retain_admission(state, first)
        retry = case.graph._emergency_admission(state, first)
        assert retry is not None and retry.usage.dropped_exchange_count == 1
        assert retry.messages[-1].content.count(material.text) == 1
        _retain_admission(state, retry)
    assert state["messages"][-1].content == "question"
    assert SAMPLE not in repr(state) and TEMP_TASK not in repr(state)
