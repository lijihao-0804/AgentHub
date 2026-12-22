"""Selection is a minimal projection, never a copy of the event or full transcript."""

import json
from copy import deepcopy

import pytest

from packages.agent_runtime.interactive import project_interactive
from packages.core.animation_catalog import ANIMATIONS
from packages.core.animation_methods import ANIMATION_METHODS
from packages.core.interactive_selection import selected_state

RUN = "a0000000-1234-4abc-8000-111111111111"
EVENT = {"run_id": RUN, "block": 0, "frame": 0}
TABLE = {"type": "table", "title": "计数", "columns": ["键", "值"], "rows": [["略", 1], ["乙", 0]]}
BARS = {"type": "bars", "title": "净值", "labels": ["略", "选中"], "values": [0, -3]}
SEQUENCE = {"type": "sequence", "title": "操作", "items": ["略", "入队"], "active": 0}
TRACE = {
    "type": "trace",
    "title": "推演",
    "frames": [
        {"caption": text, "cells": [i] * (i + 1), "active": i}
        for i, text in enumerate(["初始", "前一步", "当前", "后续"])
    ],
}
GRAPH = {
    "type": "graph",
    "title": "路线",
    "nodes": ["甲", "乙", "丙", "丁"],
    "edges": [[0, 1, 4], [1, 2, 0], [2, 1, 0]],
    "start": 0,
}
ANIMATION = {"type": "animation", "problem_id": 146}
EXAMPLE = {"type": "example", "kind": "array"}
SAMPLE = {**EXAMPLE, "input": [0, 3]}


def projected(*blocks):
    view = project_interactive({"v": 1, "blocks": list(blocks)})
    assert view is not None
    return view


def select(block, frame=0, **fields):
    return selected_state(projected(block), {**EVENT, "frame": frame, **fields})


@pytest.mark.parametrize(
    ("block", "selection"),
    [
        (TABLE, {"columns": TABLE["columns"], "row": ["乙", 0]}),
        (BARS, {"label": "选中", "value": -3}),
        (SEQUENCE, {"item": "入队", "initial_active": 0}),
    ],
)
def test_only_selected_entry(block, selection):
    view = projected(TABLE, TRACE, BARS, block)
    state = selected_state(view, {**EVENT, "block": 3, "frame": 1})
    assert state == {
        "type": block["type"],
        "title": block["title"],
        "frame": 1,
        "total": 2,
        **selection,
    }
    assert select(block, 2) is None


def test_trace_no_future_or_distant_history():
    view = projected(TRACE, TABLE)
    original = deepcopy(view)
    first = selected_state(view, EVENT)
    assert first["current"] == TRACE["frames"][0] and "previous" not in first
    state = selected_state(view, {**EVENT, "frame": 2})
    assert state["current"] == TRACE["frames"][2]
    assert state["previous"] == TRACE["frames"][1]
    assert state["total"] == 4 and "未运行" in state["source"]
    assert all(word not in str(state) for word in ("初始", "后续", "计数", RUN))
    state["current"]["cells"][0] = "changed"
    assert view == original
    assert select(TRACE, 4) is None


def test_graph_prefix_only_and_unreachable():
    view = projected(TABLE, GRAPH)
    original = deepcopy(view)
    assert selected_state(view, EVENT)["row"] == TABLE["rows"][0]
    state = selected_state(view, {**EVENT, "block": 1, "frame": 1})
    assert state == {
        **GRAPH,
        "frame": 1,
        "settled": [0, 1],
        "node": 1,
        "distances": [0, 4, 4, None],
        "parents": [None, 0, 1, None],
    }
    state["distances"][0] = 7
    state["edges"][0][2] = 9
    assert view == original
    assert select(GRAPH, 0)["distances"] == [0, 4, None, None]
    assert select(GRAPH, 3) is None


def test_graph_requires_intact_server_steps():
    assert selected_state({"v": 1, "blocks": [GRAPH]}, EVENT) is None
    for patch in (
        {"node": False},
        {"node": 2},
        {"parents": []},
        {"distances": [False, 4, None, None]},
        {"distances": [0, 4.0, None, None]},
        {"run_id": RUN},
    ):
        view = projected(GRAPH)
        view["blocks"][0]["steps"][0].update(patch)
        assert selected_state(view, EVENT) is None


def test_animation_topic_or_untrusted_cue():
    topic = {**ANIMATION, "title": ANIMATIONS[146], "method": ANIMATION_METHODS[146]}
    assert select(ANIMATION) == topic
    assert select(ANIMATION, 1) is None
    state = select(ANIMATION, 4095, cue="移" * 120)
    assert state["frame"] == 4095 and state["cue"] == "移" * 120
    assert "自报" in state["source"] and "不是执行结果" in state["source"]
    for cue in (None, "", "x" * 121, "[[ui:none]]", "x.com", "a\nb", True):
        assert select(ANIMATION, cue=cue) is None


@pytest.mark.parametrize("block", [TABLE, BARS, SEQUENCE, TRACE, GRAPH, ANIMATION, EXAMPLE])
def test_no_cross_component_payload_or_identifiers(block):
    if block["type"] != "example":
        assert select(block, sample=SAMPLE) is None
    if block["type"] != "animation":
        assert select(block, cue="移动") is None
    assert select(block, sample=SAMPLE, cue="移动") is None
    state = select(block)
    assert state
    text = json.dumps(state)
    assert RUN not in text and "_id" not in text.replace("problem_id", "")


@pytest.mark.parametrize(
    "patch",
    [
        {"run_id": RUN.upper()},
        {"run_id": RUN.replace("-", "")},
        {"run_id": None},
        {"run_id": "00000000-0000-0000-0000-000000000000"},
        {"thread_id": RUN},
        *({"block": v} for v in (-1, 1, 4, False, 0.0, "0", None)),
        *({"frame": v} for v in (-1, 4096, True, 0.0, "1", None)),
    ],
)
def test_event_rejected(patch):
    assert selected_state(projected(ANIMATION), {**EVENT, "cue": "步骤", **patch}) is None


def test_incomplete_selection_and_malformed_source():
    for key in EVENT:
        assert (
            selected_state(projected(TABLE), {k: v for k, v in EVENT.items() if k != key}) is None
        )
    for value in (
        None,
        [],
        {},
        {"v": 1, "blocks": []},
        {"v": 1, "blocks": [TABLE] * 5},
        {"v": 1, "blocks": [{**TABLE, "run_id": RUN}]},
    ):
        assert selected_state(value, EVENT) is None


def test_example_selection_matches_delegate():
    from packages.core.interactive_examples import example_state

    assert select(EXAMPLE, 1) is None
    for bad in (
        None,
        {},
        EXAMPLE,
        {**SAMPLE, "input": []},
        {**SAMPLE, "target": 3},
        {"type": "example", "kind": "sliding_window", "input": "abc"},
    ):
        assert select(EXAMPLE, sample=bad) is None
    for block, sample in ((EXAMPLE, SAMPLE), (SAMPLE, None), (SAMPLE, {**SAMPLE, "input": [5]})):
        fields = {} if sample is None else {"sample": sample}
        state = select(block, **fields)
        assert state and state == example_state(block, 0, sample)
        assert select(block, 4095, **fields) is None
