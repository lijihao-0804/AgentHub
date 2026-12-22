"""Per-run presentation choices and the public step metadata boundary."""

import subprocess
import sys
from dataclasses import FrozenInstanceError
from pathlib import Path
from uuid import uuid4

import pytest

from packages.agent_runtime.runtime_projection import _safe_step_metadata
from packages.agent_runtime.turn_material import (
    TurnMaterial,
    bind_turn_material,
    current_turn_material,
    prepare_material,
    restore_material,
)
from packages.agent_templates import teaching
from packages.core import presentation
from packages.core.errors.exceptions import AgentHubError
from packages.model_gateway.contracts import ModelMessage


def test_core_presentation_cold_import_is_independent():
    subprocess.run(
        [
            sys.executable,
            "-B",
            "-S",
            "-c",
            "import sys; import packages.core.presentation; "
            "assert not any(name.startswith(('apps.', 'packages.agent_', 'pydantic')) "
            "for name in sys.modules)",
        ],
        cwd=Path(__file__).resolve().parents[2],
        check=True,
        timeout=10,
    )


def test_public_catalog_retains_order_hash_and_read_only_mappings():
    assert teaching.PROBLEM_BY_KIND is presentation.PROBLEM_BY_KIND
    assert teaching.KIND_BY_PROBLEM is presentation.KIND_BY_PROBLEM
    order = (146, 704, 3, 283, 206, 94, 207, 70, 20, 1)
    assert tuple(teaching.PROBLEM_BY_KIND.values()) == tuple(teaching.KIND_BY_PROBLEM) == order
    assert teaching.CATALOG_HASH == (
        "6e0b07e5d4f092e31b4bcfd2985089c1fda34cf21f5408010976ec4ffe252812"
    )
    with pytest.raises(TypeError):
        teaching.PROBLEM_BY_KIND["tree"] = 1
    with pytest.raises(TypeError):
        teaching.KIND_BY_PROBLEM[1] = "tree"


def test_runtime_choices_match_the_complete_public_catalog():
    kinds = tuple(row["kind"] for row in teaching.catalog())
    assert len(kinds) == 10
    material = TurnMaterial(uuid4(), "", "temporary task", kinds)
    assert material.presentation_choices == kinds
    for kind in kinds:
        assert _safe_step_metadata(
            {
                "presentation_v1": kind,
                "presentation_choices": kinds,
                "model_task": material.model_task,
                "model_round": 1,
            }
        ) == {"presentation_v1": kind, "model_round": 1}


def test_choices_do_not_enable_other_turns_or_enter_canonical_messages():
    user = ModelMessage("user", "原始提问")
    task = "原始提问\n临时选图要求"
    material = TurnMaterial(uuid4(), "", task, ("tree", "graph"))
    ordinary = TurnMaterial(uuid4(), "context")
    assert ordinary.presentation_choices == ()
    assert TurnMaterial(uuid4(), "", task).presentation_choices == ()
    assert "tree" not in repr(material) and "临时选图要求" not in repr(material)
    with pytest.raises(FrozenInstanceError):
        material.presentation_choices = ()
    with bind_turn_material(material):
        prepared = prepare_material([user], material, run_id=material.run_id)
        assert prepared[-1].content == task
        assert restore_material(prepared, user, material) == (user,)
        with pytest.raises(AgentHubError):
            prepare_material([user], material, run_id=ordinary.run_id)
        with bind_turn_material(ordinary):
            assert current_turn_material().presentation_choices == ()
        assert current_turn_material() is material
    assert current_turn_material() is None


@pytest.mark.parametrize("task", [None, "", " \n", 1])
def test_nonempty_choices_require_a_nonblank_model_task(task):
    with pytest.raises(AgentHubError) as exc:
        TurnMaterial(uuid4(), "context", task, ("dp",))
    assert (exc.value.code, exc.value.status_code) == ("TURN_MATERIAL_INVALID", 409)


@pytest.mark.parametrize(
    "choices",
    [None, "", "dp", [], ["dp"], {"dp"}, {"dp": 1}, ("dp", "dp"), ("tree",) * 11],
)
def test_only_short_unique_tuples_are_accepted(choices):
    with pytest.raises(AgentHubError) as exc:
        TurnMaterial(uuid4(), "", "task", choices)
    assert exc.value.code == "TURN_MATERIAL_INVALID"


class _StringSubclass(str):
    pass


@pytest.mark.parametrize(
    "value",
    [
        None,
        False,
        146,
        1.0,
        b"tree",
        _StringSubclass("tree"),
        "",
        "none",
        "lru_cache-v1",
        "LRU_CACHE",
        "tree\n",
        " dp",
        "graph\u200b",
        "[[view:tree]]\n",
        "tree\nprivate body",
        ["tree"],
        ("tree",),
        {"kind": "tree"},
    ],
)
def test_invalid_kinds_reject_material_and_drop_only_the_unsafe_field(value):
    with pytest.raises(AgentHubError) as exc:
        TurnMaterial(uuid4(), "", "private task", ("graph", value))
    assert exc.value.code == "TURN_MATERIAL_INVALID"
    assert "private" not in str(exc.value)
    assert _safe_step_metadata({"presentation_v1": value, "input_tokens": 7}) == {"input_tokens": 7}
