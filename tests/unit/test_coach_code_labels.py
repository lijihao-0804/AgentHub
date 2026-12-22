"""Static line labels share the presentation transport, never the public example namespace."""

from uuid import uuid4

import pytest

from packages.agent_runtime.presentation import PresentationParser, split_presentation
from packages.agent_runtime.runtime_projection import _safe_step_metadata
from packages.agent_runtime.turn_material import TurnMaterial, bind_turn_material
from packages.core.errors.exceptions import AgentHubError
from packages.core.presentation import (
    PROBLEM_BY_KIND,
    code_choices,
    is_presentation_kind_v1,
    is_presentation_label_v1,
    parse_code_label,
)
from tests.unit.test_coach_presentation_inference import _case, _deltas, _metadata

CATEGORIES = ("boundary", "logic", "implementation", "complexity", "syntax")


@pytest.mark.asyncio
@pytest.mark.parametrize("label", ["boundary_3", "boundary_2", "tree"])
async def test_inference_requires_a_real_line_and_never_checkpoints_the_attachment(label):
    source = "def total(values):\r\n\r\n    return sum(values[1:])"
    body = "静态走查，未运行。请检查首元素是否被遗漏。"
    case = _case("stream", f"[[view:{label}]]\n{body}")
    material = TurnMaterial(case.graph.run.id, source, "review", code_choices(source))
    with bind_turn_material(material):
        result = await case.graph.model(case.state)
    assert source in case.requests[0].messages[-1].content
    assert "".join(_deltas(case.graph)) == result["final_output"] == body
    metadata = _metadata(case.graph)
    if label == "boundary_3":
        assert metadata["presentation_v1"] == label
    else:
        assert "presentation_v1" not in metadata
    assert "values[1:]" not in repr((result, metadata))


@pytest.mark.parametrize("newline", ["\n", "\r\n"])
def test_blank_lines_keep_their_positions_but_are_not_targets(newline):
    source = newline.join(["", "\t ", "  if i == n:", "\u200b", "    return 0", ""])
    choices = code_choices(source)
    assert choices == tuple(f"{name}_{line}" for line in (3, 5) for name in CATEGORIES)
    assert split_presentation("[[view:boundary_3]]\n正文", choices) == ("正文", "boundary_3")
    for unavailable in ("logic_4", "syntax_6", "tree", "none"):
        assert split_presentation(f"[[view:{unavailable}]]\n正文", choices) == ("正文", None)


def test_complete_file_at_limit_is_accepted_without_exposing_source():
    source = "private_source_marker()\r\n" * 200
    choices = code_choices(source)
    assert len(set(choices)) == len(choices) == 1000
    material = TurnMaterial(uuid4(), source, "review", choices)
    assert material.presentation_choices == choices and "private_source_marker" not in repr(
        material
    )
    assert code_choices(source + "x") == code_choices(source + "\n") == ()
    assert code_choices("\n" * 200 + "x") == ()
    for value in choices:
        assert is_presentation_label_v1(value) and not is_presentation_kind_v1(value)
        category, line = parse_code_label(value)
        assert category in CATEGORIES and 1 <= line <= 200 and value == f"{category}_{line}"
    parser = PresentationParser(choices)
    assert parser.feed("[[view:implementation_2") == ""
    assert parser.feed("00]]\n正文") + parser.finish() == "正文"
    assert parser.choice == "implementation_200"
    assert _safe_step_metadata(
        {"presentation_v1": parser.choice, "source": source, "choices": choices}
    ) == {"presentation_v1": "implementation_200"}


@pytest.mark.parametrize(
    "source",
    [
        None,
        b"x",
        "",
        " \n\t\r\n",
        "\u200b\ufeff",
        "x\n…已截断…\ny",
        "x…【中间已截断】…y",
        "当前练习 146\r\n\r\n语言 Python\r\n\r\n编辑器代码\r\nreturn 1",
        "x\r",
        "x\r\r\ny",
        *(f"x{char}y" for char in "\r\v\f\x1c\x1d\x1e\x85\u2028\u2029\x00\ud800"),
    ],
)
def test_unreliable_line_numbers_produce_no_choices(source):
    assert code_choices(source) == ()


class _StringSubclass(str):
    pass


@pytest.mark.parametrize(
    "value",
    [
        None,
        True,
        3,
        b"logic_1",
        ["logic_1"],
        {"line": 3},
        _StringSubclass("logic_1"),
        "logic_0",
        "logic_201",
        "logic_01",
        "logic_-1",
        "logic_+1",
        "logic_３",
        "logic_١",
        "logic_1\n",
        " syntax_3",
        "syntax_3 ",
        "logic_3.0",
        "logic_3_extra",
        "logic_" + "1" * 5000,
        "LOGIC_3",
        "code_trace_1",
        "patch_1",
        "none",
        "[[view:syntax_3]]",
    ],
)
def test_invalid_labels_cannot_enter_choices_or_step_metadata(value):
    assert parse_code_label(value) is None
    assert not is_presentation_label_v1(value)
    assert _safe_step_metadata({"presentation_v1": value, "input_tokens": 2}) == {"input_tokens": 2}
    with pytest.raises(AgentHubError, match="Turn material"):
        TurnMaterial(uuid4(), "", "task", ("logic_3", value))


def test_public_kinds_stay_separate_and_material_rejects_mixed_or_repeated_labels():
    for kind in PROBLEM_BY_KIND:
        assert is_presentation_kind_v1(kind) and is_presentation_label_v1(kind)
        assert parse_code_label(kind) is None
        assert _safe_step_metadata({"presentation_v1": kind}) == {"presentation_v1": kind}
    for choices in (
        ("tree", "logic_1"),
        ("logic_1", "tree"),
        ("logic_1",) * 2,
        ("logic_1",) * 1001,
    ):
        with pytest.raises(AgentHubError) as exc:
            TurnMaterial(uuid4(), "", "task", choices)
        assert exc.value.code == "TURN_MATERIAL_INVALID"
    with pytest.raises(AgentHubError):
        TurnMaterial(uuid4(), "source", None, ("logic_1",))
