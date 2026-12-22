"""Exercise the real stream and sync model node, not only the view parser."""

import json
from dataclasses import replace

import pytest

from apps.api.coach_input import CoachTurn
from apps.api.coach_lesson import lesson_task
from apps.api.coach_presentation import plan_presentation
from packages.agent_runtime.interactive import project_interactive, resolve_interactive
from packages.agent_runtime.turn_material import bind_turn_material
from scripts.coach_interactive_eval import cases
from tests.unit.test_coach_presentation_inference import BODY, _case, _deltas, _metadata


@pytest.mark.parametrize("sample", cases())
@pytest.mark.parametrize("mode", ["stream", "sync"])
@pytest.mark.asyncio
async def test_one_model_round_view_is_private(mode, sample):
    payload = CoachTurn(client_token="e" * 32, **sample["body"])
    plan = plan_presentation(payload, lesson=lesson_task(payload))
    wanted = sample["expected"]
    if wanted is None:
        assert plan is None
        return
    assert plan and payload.input_text in plan.model_task
    marker = "[[ui:" + json.dumps(wanted, ensure_ascii=False) + "]]\n"
    case = _case(mode, marker + BODY)
    material = replace(
        case.material,
        model_task=plan.model_task,
        presentation_choices=plan.choices,
        view_problem_id=plan.view_problem_id,
    )
    with bind_turn_material(material):
        result = await case.graph.model(case.state)
    assert result["final_output"] == BODY
    assert "[[ui:" not in repr(result)
    assert "".join(_deltas(case.graph)) == (BODY if mode == "stream" else "")
    assert "coach_view" not in _metadata(case.graph)
    assert case.graph.service._append_step.await_args.kwargs["coach_view"] == wanted


@pytest.mark.parametrize(
    "text",
    [
        "别给我动画，解释 LRU",
        "不需要图解。",
        "只用文字解释",
        "第146题和第3题一起演示",
        "请播放#-1。",
        "请播放#0。",
        "第1.5题",
        "题号" + "1" * 100,
        "no animation please",
    ],
)
def test_plain_answer_veto(text):
    turn = CoachTurn(input_text=text, presentation="interactive-v1", client_token="e" * 32)
    assert plan_presentation(turn) is None


@pytest.mark.parametrize(
    "raw",
    [
        '{"v":1,"blocks":[{"type":"animation","problem_id":1,"problem_id":146}]}',
        '{"v":1,"blocks":[{"type":"animation","problem_id":146.0}]}',
        '{"v":1,"blocks":[{"type":"animation","problem_id":3}]}',
        '{"v":1,"blocks":[{"type":"example","kind":"binary_search"}]}',
        '{"v":1,"blocks":[{"type":"animation","problem_id":NaN}]}',
        '{"v":1,"blocks":[{"type":"animation","problem_id":146,"url":"file:"}]}',
        "[" * 5000 + "]" * 5000,
    ],
)
def test_reject_forged_or_wrong_problem(raw):
    assert resolve_interactive(raw, 146) is None


@pytest.mark.parametrize("title", ["3. 无重复字符的最长子串", "LC460", "第1题"])
def test_disagreeing_page_title_is_not_a_topic(title):
    turn = CoachTurn(
        input_text="用动画解释本题",
        page_context={"title": title, "problem_id": 146},
        presentation="interactive-v1",
        client_token="e" * 32,
    )
    assert plan_presentation(turn) is None


@pytest.mark.parametrize(("label", "fact"), [("第716题", "最大堆"), ("LRU缓存", "移头")])
def test_animation_uses_the_real_renderer_method(label, fact):
    payload = CoachTurn(
        input_text=f"演示{label}", presentation="interactive-v1", client_token="e" * 32
    )
    plan = plan_presentation(payload)
    assert plan and fact in plan.model_task


def test_catalog_comparison_requires_titles_and_checks_duplicates(tmp_path):
    from packages.core.animation_catalog import ANIMATIONS
    from scripts.coach_interactive_probe import check_catalog

    path = tmp_path / "catalog.json"
    mapping = {str(k): [v, "", "", ""] for k, v in ANIMATIONS.items()}
    path.write_text(json.dumps(mapping), "utf8")
    assert check_catalog(path) == len(mapping)
    mapping["716"][0] = "incorrect"
    path.write_text(json.dumps(mapping), "utf8")
    with pytest.raises(ValueError, match="mismatch"):
        check_catalog(path)
    path.write_text('{"1":[],"1":[]}', "utf8")
    with pytest.raises(ValueError, match="duplicate"):
        check_catalog(path)


@pytest.mark.asyncio
@pytest.mark.parametrize("poison", [False, True])
async def test_composed_view_uses_ordered_model_output_only(poison):
    turn = CoachTurn(
        input_text="用步骤条、表格和柱图把工序和库存量放在一起。",
        presentation="interactive-v1",
        client_token="e" * 32,
    )
    plan = plan_presentation(turn)
    assert all('"type":"' + name + '"' in plan.model_task for name in ("sequence", "table", "bars"))
    sequence = {"type": "sequence", "title": "工序", "items": ["入库", "转运", "出库"], "active": 1}
    table = {
        "type": "table",
        "title": "库存",
        "columns": ["名称", "件数"],
        "rows": [["布", 14], ["纸", -6]],
    }
    chart = {"type": "bars", "title": "库存增减", "labels": ["布", "纸"], "values": [14, -6]}
    if poison:
        table["endpoint"] = "fake"
    view = {"v": 1, "blocks": [sequence, table, chart]}
    raw = "[[ui:" + json.dumps(view, ensure_ascii=False) + "]]\n" + BODY
    case = _case("stream", raw)
    with bind_turn_material(
        replace(case.material, model_task=plan.model_task, presentation_choices=plan.choices)
    ):
        result = await case.graph.model(case.state)
    private = case.graph.service._append_step.await_args.kwargs.get("coach_view")
    assert private == (None if poison else view)
    assert result["final_output"] == BODY == "".join(_deltas(case.graph))
    assert "库存增减" not in repr(_metadata(case.graph)) + repr(result)


def test_real_calculation_is_distinct_from_generated_frames():
    block = dict(
        type="graph",
        title="线路",
        nodes=["东", "西", "南", "北"],
        edges=[[0, 1, 3], [0, 2, 1], [2, 1, 1]],
        start=0,
    )
    raw = {"v": 1, "blocks": [block]}
    from_model = resolve_interactive(json.dumps(raw), None)
    assert raw == from_model
    projected = project_interactive(from_model)
    steps = projected["blocks"][0]["steps"]
    assert [s["node"] for s in steps] == [0, 2, 1]
    assert steps[-1]["distances"] == [0, 2, 1, None]
    assert steps[-1]["parents"] == [None, 2, 0, None]
    assert "steps" not in from_model["blocks"][0]
    assert resolve_interactive(json.dumps(projected), None) is None
    assert project_interactive(projected) is None


def test_unknown_topic_can_render_custom_frames_but_not_a_different_exercise():
    payload = CoachTurn(
        input_text="演示第9999题，逐轮把2和1按升序交换。",
        presentation="interactive-v1",
        client_token="e" * 32,
    )
    plan = plan_presentation(payload)
    assert plan.view_problem_id == 9999
    assert '"type":"trace"' in plan.model_task and '"type":"graph"' in plan.model_task
    value = dict(
        v=1,
        blocks=[
            dict(
                type="trace",
                title="排序",
                frames=[
                    dict(caption="初始", cells=[2, 1], active=0),
                    dict(caption="交换", cells=[1, 2], active=1),
                ],
            )
        ],
    )
    assert resolve_interactive(json.dumps(value), 9999) == value
    assert resolve_interactive(json.dumps(cases()[0]["expected"]), 9999) is None


@pytest.mark.parametrize(
    "question", ["用 [0,9,1] 演示移动零", "演示移动零，改用覆盖", "请用小顶堆处理"]
)
def test_existing_player_cannot_override_custom_intent(question):
    raw = json.dumps({"v": 1, "blocks": [dict(type="animation", problem_id=283)]})
    assert resolve_interactive(raw, 283, question) is None
    assert resolve_interactive(raw, 283, "请播放原题动画")
    raw = json.dumps({"v": 1, "blocks": [dict(type="example", kind="array", input=[0, 9, 1])]})
    assert resolve_interactive(raw, 283, "用 [0,9,1] 演示移动零")


def test_overridden_method_not_injected_into_animation_prompt():
    turn = CoachTurn(
        input_text="第347题请用小顶堆演示。", client_token="a" * 32, presentation="interactive-v1"
    )
    task = plan_presentation(turn).model_task
    assert "桶排序" not in task and "禁止固定动画" in task


def test_model_cannot_substitute_literal_user_data_or_an_unrelated_animation():
    def resolve(block, question):
        return resolve_interactive(json.dumps(dict(v=1, blocks=[block])), None, question)

    assert not resolve(dict(type="animation", problem_id=146), "用动画演示最大栈")
    assert not resolve(dict(type="animation", problem_id=3), "第3题，用 abba 逐步演示滑窗")
    assert not resolve(dict(type="example", kind="array", input=[9, 0]), "用[0,2]演示移零")
    assert resolve(dict(type="example", kind="array", input=[0, 2]), "用[0,2]演示移零")
    for case in cases()[:5]:
        view = case["expected"]
        assert resolve(view["blocks"][0], case["body"]["input_text"]) == view
