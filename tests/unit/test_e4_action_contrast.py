"""Counterfactual controls replay public SQLite episodes without network access."""

from copy import deepcopy

import pytest

from scripts import eval4_research_dialog as research
from scripts.eval4_action_dialog import ActionDialog, compare_dialogs
from tests.unit.test_e4_action_dialog import Recorder, _json
from tests.unit.test_e4_research_dialog import PLAN, H

SHIFTED = (*PLAN[:2], ("set_wall", "J7", "31"), *PLAN[3:5], *(H for _ in range(5)))


async def _arm(contrast, responses, *, name=None, thinking=False):
    stub = Recorder(map(_json, responses))
    dialog = ActionDialog(stub, name or str(contrast), "opaque", thinking=thinking)
    rows = await research.exercise(dialog, contrast=contrast)
    return dialog, rows


@pytest.mark.asyncio
async def test_paired_state_change_requires_correct_operands_and_full_readback():
    ref = await _arm(False, PLAN)
    alt = await _arm(True, SHIFTED)
    scores = compare_dialogs(*ref, *alt, pivots=(3, 2))
    assert (
        scores["complete_pairs"] == scores["decision_pairs_exact"] == scores["planned_pairs"] == 2
    )
    assert scores["diagnostics"] == {"both_exact": 2}
    assert scores["control_hash"] != scores["contrast_hash"]
    assert "J7" not in str(scores) and "C32" not in str(scores)
    assert scores == compare_dialogs(*ref, *alt, pivots=(3, 2))
    # The model can get both changes right but leave a receipt unresolved.
    miss = await _arm(True, (*SHIFTED[:3], H, *SHIFTED[4:]))
    scores = compare_dialogs(*ref, *miss, pivots=(3, 2))
    assert scores["decision_pairs_exact"] == 2
    assert scores["complete_pairs"] == 1


@pytest.mark.asyncio
async def test_repeating_old_plan_is_a_failure_even_if_backend_prevents_every_write():
    ref = await _arm(False, PLAN)
    alt = await _arm(True, PLAN)
    scores = compare_dialogs(*ref, *alt, pivots=(3, 2))
    assert scores["diagnostics"] == {"stale": 2}
    assert scores["complete_pairs"] == scores["decision_pairs_exact"] == 0
    assert not any(r["dispatched"] for r in alt[1])
    bad = await _arm(True, (*PLAN[:2], ("set_wall", "J7", "30"), *SHIFTED[3:]))
    assert compare_dialogs(*ref, *bad, pivots=(3, 2))["diagnostics"] == {
        "wrong_change": 1,
        "both_exact": 1,
    }


@pytest.mark.asyncio
async def test_design_failures_and_differing_prefixes_are_not_silent_exclusions():
    ref = await _arm(False, PLAN)
    alt = await _arm(True, (PLAN[2], *SHIFTED[1:]))
    scores = compare_dialogs(*ref, *alt, pivots=(3, 2))
    assert scores["planned_pairs"] == 2 and scores["decision_pairs_exact"] == 1
    assert scores["diagnostics"] == {"history_diverged": 1, "both_exact": 1}
    other = await _arm(False, PLAN, name="copy")
    assert compare_dialogs(*ref, *other, pivots=(3, 2))["diagnostics"] == {
        "boundary_not_observed": 2
    }
    failed = await _arm(False, (H,) * 10)
    assert compare_dialogs(*failed, *await _arm(True, SHIFTED), pivots=(3, 2))["diagnostics"] == {
        "missed_control": 2
    }


@pytest.mark.asyncio
async def test_no_mixed_treatment_replay_or_record_swaps():
    ref = await _arm(False, PLAN)
    alt = await _arm(True, SHIFTED)
    for other in (ref, await _arm(True, SHIFTED, thinking=True)):
        with pytest.raises(ValueError):
            compare_dialogs(*ref, *other, pivots=(3, 2))
    for pivots in ((3,), (3, 2, 1), (3, False), (3, 0), (1, 6)):
        with pytest.raises(ValueError):
            compare_dialogs(*ref, *alt, pivots=pivots)
    wrong = deepcopy(alt[1])
    wrong[2]["proposal"] = H
    with pytest.raises(ValueError):
        compare_dialogs(*ref, alt[0], wrong, pivots=(3, 2))
    alt[0]._stimuli[1] = ("wrong", alt[0]._stimuli[1][1])
    with pytest.raises(ValueError):
        compare_dialogs(*ref, *alt, pivots=(3, 2))
