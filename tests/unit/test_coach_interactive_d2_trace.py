"""Exercise trace framing independently of any renderer or live model."""

import json
from dataclasses import replace

import pytest

from packages.agent_runtime.presentation import PresentationParser, split_presentation
from packages.agent_runtime.turn_material import bind_turn_material
from tests.unit.test_coach_interactive_d2 import (
    BARS,
    SEQUENCE,
    TABLE,
    UI,
    _check,
    _compose,
    _stream,
    _utf8_chunks,
)
from tests.unit.test_coach_presentation_inference import _case, _deltas, _metadata

BODY = "先合并相邻区间，再比较下一段。\r\n空输入时直接返回。"
TRACE = {
    "type": "trace",
    "title": "合并区间",
    "frames": [
        {"caption": 'PRIVATE 比较 "右端" 与左端', "cells": ["[1,4]", "[3,6]"], "active": 1},
        {"caption": '保留 } 与 [ 以及 \\"', "cells": ["[1,6]"], "active": 0},
        {"caption": "追加区间 {", "cells": [-999999, "}", "\\", 999999], "active": 3},
    ],
}
RAW = _compose(TRACE)
MARKER = f"[[ui:{RAW}]]"


@pytest.mark.parametrize("escape", [True, False])
def test_trace_quotes_brackets_and_unequal_frames_at_every_split(escape):
    raw = json.dumps(json.loads(RAW), ensure_ascii=escape, separators=(",", ":"))
    text = f"\t[[ui:{raw}]]\r\n{BODY}"
    _check(text, BODY, raw)
    assert _stream(_utf8_chunks(text)) == (BODY, raw)


def _long_trace(size: int, ending: str) -> str:
    frames = [
        {"caption": str(i) + "步" * 78, "cells": ["树" * 24] * 12, "active": i} for i in range(12)
    ]
    # Escaping a CJK character adds five wire characters without changing its value.
    # Vary one caption by up to four characters to hit the exact terminator boundary.
    raw = _compose(TABLE, {**TRACE, "frames": frames}, BARS, SEQUENCE)
    gap = size - len(f"[[ui:{raw}]]{ending}")
    shrink = (-gap) % 5
    raw = raw.replace("步", "", shrink)
    return raw.replace("树", r"\u6811", (gap + shrink) // 5)


@pytest.mark.parametrize("size", [12_287, 12_288, 12_289])
@pytest.mark.parametrize("ending", ["\n", "\r\n"])
def test_twelve_frames_at_wire_limit(size, ending):
    raw = _long_trace(size, ending)
    line = f"[[ui:{raw}]]{ending}"
    assert len(line) == size
    assert len(json.loads(raw)["blocks"][1]["frames"]) == 12
    expected = (BODY, raw if size <= 12_288 else None)
    assert split_presentation(line + BODY, UI) == expected
    assert _stream(line + BODY) == expected
    assert _stream(_utf8_chunks(line + BODY)) == expected
    parser = PresentationParser(UI)
    for delta in _utf8_chunks(line[:-1]):
        assert parser.feed(delta) == ""
        assert parser.choice is None
    assert parser.feed("\n" + BODY) + parser.finish() == BODY
    assert parser.choice == expected[1]


def test_every_truncated_trace_prefix_after_marker_is_private():
    for cut in range(len("[[ui:"), len(MARKER) + 1):
        partial = MARKER[:cut]
        assert split_presentation(partial, UI) == ("", None)
        assert _stream((MARKER + "\n正文\n", partial, "")) == ("正文\n", None)
    assert _stream(_utf8_chunks(MARKER + "\r")) == ("", None)


@pytest.mark.asyncio
@pytest.mark.parametrize("raw", [RAW, _long_trace(12_288, "\r\n")], ids=["symbols", "limit"])
async def test_accepted_trace_reaches_only_private_step_after_stream(raw):
    text = f"[[ui:{raw}]]\r\n{BODY}"
    case = _case("stream", text, chunks=list(_utf8_chunks(text)))
    with bind_turn_material(replace(case.material, presentation_choices=UI)):
        result = await case.graph.model(case.state)
    assert "".join(_deltas(case.graph)) == result["final_output"] == BODY
    assert "frames" not in repr(result)
    assert "coach_view" not in _metadata(case.graph)
    assert case.graph.service._append_step.await_args.kwargs.get("coach_view") == json.loads(raw)


@pytest.mark.parametrize(
    "control",
    [
        "\ufeff" + MARKER,
        "~~~json\r\n" + MARKER + "\r\n~~~",
        MARKER + "\n" + MARKER,
        MARKER.replace('"frames":[', '"frames":[\r\n'),
        MARKER.replace("PRIVATE", "首帧\nPRIVATE"),
        MARKER.replace("PRIVATE", "[[ui:none]] PRIVATE"),
        MARKER.replace("PRIVATE", "树" * 13_000 + "\nPRIVATE"),
        MARKER.replace('"active":3', '"active":4'),
        MARKER.replace('"active":3', '"active":3,"active":1'),
        MARKER.replace('"active":3', '"active":'),
    ],
    ids=[
        "bom",
        "fenced",
        "repeated",
        "multiline",
        "broken-string",
        "nested",
        "oversize-continuation",
        "bad-final-frame",
        "duplicate-index",
        "missing-value",
    ],
)
@pytest.mark.asyncio
async def test_bad_trace_releases_only_body_in_model_stream_and_final(control):
    text = control + "\r\n" + BODY
    chunks = list(_utf8_chunks(text))
    assert _stream(chunks) == split_presentation(text, UI)
    case = _case("stream", text, chunks=chunks)
    with bind_turn_material(replace(case.material, presentation_choices=UI)):
        result = await case.graph.model(case.state)
    assert "".join(_deltas(case.graph)) == result["final_output"] == BODY
    assert "PRIVATE" not in repr(result)
    assert "coach_view" not in _metadata(case.graph)
    assert case.graph.service._append_step.await_args.kwargs.get("coach_view") is None
