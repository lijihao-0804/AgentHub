"""Lesson intent, request identity and source provenance at the route boundary."""

import json

import pytest
from pydantic import ValidationError

from apps.api.coach_input import CoachTurn
from apps.api.coach_material import contains_full_source, render_material
from tests.unit.test_coach_grant import _signed
from tests.unit.test_coach_v1_material import BASE, route

__all__ = ["route"]

_SOURCE = "def total(a):\n\n    return sum(a[1:])"
_CODE = {"study_mode": "code", "presentation": "code-v1", "practice_snapshot": _SOURCE}


@pytest.mark.parametrize(
    "fields",
    [
        {"teaching_step": "solution"},
        {"study_mode": "review", "teaching_step": "demo"},
        {"study_mode": "hint", "teaching_step": None},
        {"study_mode": "hint", "teaching_step": 1},
        {"study_mode": "hint", "teaching_step": "all"},
        {"study_mode": "code", "presentation": "code-v1"},
        {**_CODE, "teaching_step": "key"},
        {**_CODE, "code_annotation": {"line": 3}},
        {**_CODE, "executed": True},
    ],
)
def test_modes_cannot_authorize_other_capabilities(fields):
    with pytest.raises(ValidationError):
        CoachTurn(**BASE, **fields)


@pytest.mark.asyncio
async def test_explicit_lesson_cannot_silently_use_learning_data(route):
    facts = {"progress": {"problem_id": 146, "rounds": 0, "submits": 0, "ac_submits": 0}}
    grant = _signed(route.scope, facts=facts).model_dump(exclude_none=True)
    for fields in (_CODE, {"study_mode": "hint", "teaching_step": "key"}):
        with pytest.raises(ValidationError):
            await route.send(**fields, learning_context=grant)
    route.reserve.assert_not_awaited()
    route.submit.assert_not_awaited()


@pytest.mark.asyncio
async def test_only_current_lesson_is_in_prompt_and_request_hash_changes(route):
    page = {"problem_id": 146, "public_notes": "DO_NOT_GIVE_AWAY_SOLUTION"}
    for step in ("orient", "key", "attempt", "feedback", "transfer", "solution"):
        await route.send(study_mode="hint", teaching_step=step, page_context=page)
        sent = route.submit.await_args.kwargs
        assert sent["model_task"] and sent["input_text"] == BASE["input_text"]
        assert not sent["presentation_choices"]
        assert "只提示第一步" not in sent["material_text"]
        assert json.loads(sent["material_text"].splitlines()[-1]) == {
            "page_context": {"problem_id": 146}
        }
    assert len({call.kwargs["digest"] for call in route.reserve.await_args_list}) == 6
    await route.send(study_mode="hint")
    legacy = route.submit.await_args.kwargs
    assert "只提示第一步" in legacy["material_text"]
    assert not legacy["model_task"]


@pytest.mark.asyncio
async def test_json_escape_expansion_can_clip_one_line_and_must_disable_highlighting(route):
    source = "print('" + "\\" * 7980 + "')"
    await route.send(**{**_CODE, "practice_snapshot": source})
    sent = route.submit.await_args.kwargs
    assert "中间已截断" in sent["material_text"]
    assert not contains_full_source(sent["material_text"], source)
    assert not sent["presentation_choices"]
    assert "静态" in sent["material_text"]


@pytest.mark.asyncio
async def test_empty_line_is_counted_but_not_annotatable(route):
    await route.send(**_CODE)
    sent = route.submit.await_args.kwargs
    assert contains_full_source(sent["material_text"], _SOURCE)
    assert not contains_full_source(sent["material_text"], _SOURCE.replace("\n\n", "\n"))
    assert "logic_3" in sent["presentation_choices"]
    assert "logic_2" not in sent["presentation_choices"]
    assert "sum(a[1:])" not in sent["model_task"]


def test_only_verified_json_source_counts():
    assert not contains_full_source("not-json", _SOURCE)
    assert not contains_full_source(render_material({"study_mode": "code"}), _SOURCE)
    assert not contains_full_source("{}", None)
