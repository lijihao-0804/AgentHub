"""Synthetic Coach wire checks through inference and the public view projection."""

import json
from dataclasses import replace

import pytest

from packages.agent_runtime.interactive import project_interactive
from packages.agent_runtime.presentation import CoachOutputParser
from packages.agent_runtime.turn_material import bind_turn_material
from tests.unit.test_coach_presentation_inference import _case, _deltas, _metadata

UI = ("interactive_v1",)
BODY = "比较两种路径。\r\n保留原文。"
LEGACY = "[[view:tree]]\r\n"
GRAPH = {
    "type": "graph",
    "title": "路径",
    "nodes": ["甲", "乙", "丙"],
    "edges": [[0, 1, 7], [0, 2, 0], [2, 1, 3]],
    "start": 0,
}
DATA = [
    {"type": "table", "title": "记录", "columns": ["值"], "rows": [[0], [-1]]},
    {"type": "bars", "title": "差值", "labels": ["甲", "乙"], "values": [-1, 0]},
    {"type": "sequence", "title": "次序", "items": ["读", "写"], "active": 1},
]


def _header(view):
    return "[[ui:" + json.dumps(view, ensure_ascii=False, separators=(",", ":")) + "]]\r\n"


async def _infer(mode, final, stream=None, **options):
    case = _case(mode, final, chunks=list(final if stream is None else stream))
    choices = () if options.get("redact_interactive") else UI
    with bind_turn_material(replace(case.material, presentation_choices=choices, **options)):
        result = await case.graph.model(case.state)
    meta = _metadata(case.graph)
    saved = case.graph.service._append_step.await_args.kwargs.get("coach_view")
    return result, "".join(_deltas(case.graph)), meta, saved


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "demo",
    [
        GRAPH,
        {"type": "example", "kind": "array", "input": [0, -1]},
        {"type": "animation", "problem_id": 1},
        {
            "type": "trace",
            "title": "变化",
            "frames": [
                {"caption": "初始", "cells": [0], "active": 0},
                {"caption": "追加", "cells": [0, 1], "active": 1},
            ],
        },
    ],
    ids=["graph", "example", "animation", "trace"],
)
async def test_only_completed_composition_reaches_projection(demo):
    final = {"v": 1, "blocks": [DATA[0], demo, *DATA[1:]]}
    draft = {"v": 1, "blocks": DATA}
    result, deltas, meta, saved = await _infer(
        "stream", _header(final) + BODY, _header(draft) + BODY
    )
    assert deltas == result["final_output"] == result["turn_transcript"][-1].content == BODY
    assert "[[ui:" not in repr((result, meta))
    assert saved == final
    public = project_interactive(saved)
    if demo["type"] == "graph":
        steps = public["blocks"][1].pop("steps")
        assert [step["node"] for step in steps] == [0, 2, 1]
        assert steps[-1]["distances"] == [0, 3, 0]
        assert steps[-1]["parents"] == [None, 2, 0]
    assert public == saved == final


@pytest.mark.asyncio
@pytest.mark.parametrize("redact", [False, True])
async def test_no_stream_fallback_when_final_is_invalid_or_vetoed(redact):
    valid = _header({"v": 1, "blocks": DATA})
    forged = _header({"v": 1, "blocks": [*DATA, dict(GRAPH, steps=[])]})
    result, deltas, _, saved = await _infer(
        "stream", (valid if redact else forged) + BODY, valid + BODY, redact_interactive=redact
    )
    assert deltas == result["final_output"] == BODY
    assert saved is None


@pytest.mark.parametrize("legacy_first", [True, False])
def test_conflicting_leading_controls_are_private_in_either_order(legacy_first):
    header = _header({"v": 1, "blocks": DATA})
    wire = (LEGACY + header if legacy_first else header + LEGACY) + BODY
    for cut in range(len(wire) + 1):
        parser = CoachOutputParser(UI)
        text = parser.feed(wire[:cut]) + parser.feed(wire[cut:]) + parser.finish()
        assert (text, parser.choice) == (BODY, None), cut


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["sync", "stream"])
async def test_two_private_headers_cannot_supply_a_missing_answer(mode):
    controls = _header({"v": 1, "blocks": DATA}) + LEGACY
    result, deltas, meta, saved = await _infer(mode, controls)
    assert (result.get("failure_code"), deltas, saved is None) == (
        "AGENT_MODEL_EMPTY_RESPONSE",
        "",
        True,
    )
    assert meta["empty_reason"] == "CONTROL_NO_BODY"


def _assert_wire(wire, body, choice, choices=UI):
    def check(chunks):
        parser = CoachOutputParser(choices)
        visible = "".join(parser.feed(chunk) for chunk in chunks) + parser.finish()
        assert parser.saw_control
        assert (visible, parser.choice) == (body, choice)

    check(wire)
    for cut in range(len(wire) + 1):
        check((wire[:cut], "", wire[cut:]))


@pytest.mark.parametrize("choices", [UI, ("tree",)])
@pytest.mark.parametrize("suffix", [LEGACY + "[[view:none]]\n", "[[view:tree]]", "[[view:tr"])
def test_stacked_controls_never_become_visible_at_eof(choices, suffix):
    _assert_wire("[[ui:none]]\n" + suffix, "", None, choices)


@pytest.mark.parametrize(
    "body",
    [
        "```text\n" + LEGACY + "```",
        "~~~\n" + LEGACY + "~~~",
        "> " + LEGACY,
        "正文\n" + LEGACY,
        "引用 `[[view:tree]]`。",
        "[[view:tree]] 是这里讨论的标记。",
        "[[viewpoint]]",
        "[[vi",
    ],
)
def test_literal_references_after_ui_remain_visible(body):
    header = _header({"v": 1, "blocks": DATA[:1]})
    _assert_wire(header + body, body, header[5:-4])
    _assert_wire(header + LEGACY + body, body, None)


@pytest.mark.asyncio
async def test_fragmented_mixed_response_keeps_only_prose_in_stream_and_transcript():
    wire = _header({"v": 1, "blocks": DATA}) + LEGACY + BODY
    result, deltas, meta, saved = await _infer("stream", wire)
    assert deltas == result["final_output"] == result["turn_transcript"][-1].content == BODY
    assert saved is None and "presentation_v1" not in meta
