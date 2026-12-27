"""Complete project evidence stays local to the turn, even for lossy projections."""

from dataclasses import replace
from uuid import uuid4

import pytest

from packages.agent_runtime.turn_material import (
    TurnMaterial,
    bind_turn_material,
    current_turn_material,
    prepare_material,
    restore_material,
)
from packages.core.errors.exceptions import AgentHubError
from packages.core.project_material import (
    PROJECT_REQUEST,
    interview_evidence,
    parse_material,
    selection_data,
    selection_task,
)
from packages.model_gateway.contracts import ModelMessage

USER = ModelMessage(role="user", content=PROJECT_REQUEST)


def _evidence(target=8, label="S6"):
    raw = (
        f"【{label}】团队：归档服务：目标落盘量为{target}份，耗时为2秒。"
        "【S2】团队：归档服务落盘量为8份。"
        "【S3】团队：归档服务耗时为2秒。"
    )
    evidence = interview_evidence(parse_material(raw), strategy="bound")
    assert evidence.bound
    return evidence


def _turn():
    source = _evidence()
    return TurnMaterial(
        uuid4(), selection_data(source), selection_task(source), project_source=source
    )


@pytest.mark.parametrize("change", [{"target": 9}, {"label": "S9"}])
def test_equal_projection_does_not_authorize_a_different_source(change):
    turn = _turn()
    other = _evidence(**change)
    assert (selection_data(other), selection_task(other)) == (turn.text, turn.model_task)
    with pytest.raises(AgentHubError):
        replace(turn, project_source=other)
    assert replace(turn, project_source=_evidence()) == turn


def test_cannot_strip_move_or_reproject_an_existing_project_turn():
    turn = _turn()
    other = replace(turn.project_source, bound=False)
    for change in (
        {"project_source": None},
        {"run_id": uuid4()},
        {
            "project_source": other,
            "text": selection_data(other),
            "model_task": selection_task(other),
        },
    ):
        with pytest.raises(AgentHubError):
            replace(turn, **change)


def test_changed_nested_fact_rejected_at_bind_prepare_and_restore():
    turn = _turn()
    prepared = prepare_material([USER], turn, run_id=turn.run_id)
    object.__setattr__(turn.project_source.primary, "fact", _evidence(9).primary.fact)
    with pytest.raises(AgentHubError):
        with bind_turn_material(turn):
            pytest.fail("changed evidence entered the context")
    with pytest.raises(AgentHubError):
        prepare_material([USER], turn, run_id=turn.run_id)
    with pytest.raises(AgentHubError):
        restore_material(prepared, USER, turn)


def test_pending_consumer_keeps_its_checked_evidence_and_new_reads_fail_closed():
    turn = _turn()
    with bind_turn_material(turn):
        pending = current_turn_material()
        object.__setattr__(turn.project_source.related, "label", "S8")
        assert pending.project_source == _evidence()
        with pytest.raises(AgentHubError):
            current_turn_material()
    assert current_turn_material() is None


@pytest.mark.parametrize("field", ["text", "model_task", "project_source"])
def test_direct_drift_at_consumption(field):
    turn = _turn()
    object.__setattr__(turn, field, None if field == "project_source" else "changed")
    with pytest.raises(AgentHubError):
        prepare_material([USER], turn, run_id=turn.run_id)


def test_binding_does_not_change_model_or_restored_messages():
    turn = _turn()
    plain = TurnMaterial(turn.run_id, turn.text, turn.model_task)
    prepared = prepare_material([USER], turn, run_id=turn.run_id)
    assert prepared == prepare_material([USER], plain, run_id=turn.run_id)
    assert restore_material(prepared, USER, turn) == (USER,)
    assert repr(turn) == repr(plain)
