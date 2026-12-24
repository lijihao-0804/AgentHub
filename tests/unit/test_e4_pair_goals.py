"""Exercise paired goals on the existing in-memory development simulators."""

import pytest

from packages.core.canonical.json_hash import canonical_json_hash
from scripts import eval4_education_dialog as education
from scripts import eval4_research_dialog as research
from scripts.eval4_action_dialog import ActionDialog, compare_dialogs
from scripts.eval4_dialog_goals import DialogGoals
from tests.unit.test_e4_dialog_goals import _ALT, _BASE, _Wire


async def _pair(domain="education", enabled=(True, True)):
    lab, start = (education, 0) if domain == "education" else (research, 10)
    runs = []
    for check, arm, tape in zip(enabled, ("base", "contrast"), (_BASE, _ALT), strict=True):
        dialog = ActionDialog(
            _Wire(tape[start : start + 10]),
            "pair-" + arm,
            domain,
            thinking=False,
            require_source=True,
            goal_plan=arm if check else None,
        )
        runs.extend((dialog, await lab.exercise(dialog, contrast=arm == "contrast")))
    return runs


@pytest.mark.asyncio
@pytest.mark.parametrize("domain,pivots", [("education", (2, 4)), ("research", (3, 2))])
async def test_terminal_checks_are_bound_to_both_plans_and_preserve_workflow(domain, pivots):
    runs = await _pair(domain)
    pair = compare_dialogs(*runs, pivots=pivots, include_goals=True)
    goals = pair.pop("paired_goals")
    assert pair == compare_dialogs(*runs, pivots=pivots)
    assert goals["verified_pairs"] == pair["planned_pairs"] == pair["complete_pairs"] == 2
    assert goals["transitions"]["both_achieved"] == 2
    assert {k: v["both_achieved"] for k, v in goals["by_kind"].items()} == {
        "write_to_write": 1,
        "write_to_prevent": 1,
    }
    for name, i in (("control", 0), ("contrast", 2)):
        final = runs[i].finish(runs[i + 1])["final_state"]
        assert goals[name] == {
            "verified": 2,
            "achieved": 2,
            "plan_hash": final["plan_hash"],
            "binding_hash": final["binding_hash"],
        }
    binding = goals.pop("binding_hash")
    assert binding == canonical_json_hash(
        ["paired-goals-v1", pair["design_hash"], pair["paired_readback_hash"], goals]
    )
    # A different registered pivot affects the workflow diagnostic only.
    other = compare_dialogs(*runs, pivots=(1, 1), include_goals=True)
    assert other["complete_pairs"] == 0
    assert other["paired_goals"]["transitions"] == goals["transitions"]
    assert other["paired_goals"]["binding_hash"] != binding


@pytest.mark.asyncio
@pytest.mark.parametrize("same_episode", [True, False])
async def test_terminal_drift_pairs_by_episode_not_by_arm_totals(monkeypatch, same_episode):
    original = compare_dialogs(*await _pair(), pivots=(2, 4), include_goals=True)
    seal = DialogGoals.seal

    def drift(goals, source):
        # Modify only a disposable SQLite image after the last turn readback.
        index = int(goals._contrast and not same_episode)
        if source._episode == tuple(goals._registered)[index]:
            assert source._db.execute("PRAGMA database_list").fetchone()[2] == ""
            assert source._db.execute("UPDATE meetings SET rev=rev+1").rowcount > 0
        seal(goals, source)

    monkeypatch.setattr(DialogGoals, "seal", drift)
    report = compare_dialogs(*await _pair(), pivots=(2, 4), include_goals=True)
    goals = report.pop("paired_goals")
    assert goals["binding_hash"] != original.pop("paired_goals")["binding_hash"]
    assert report == original and report["complete_pairs"] == 2
    assert goals["verified_pairs"] == 2
    assert goals["control"]["achieved"] == goals["contrast"]["achieved"] == 1
    assert goals["transitions"] == {
        "both_achieved": int(same_episode),
        "control_only": int(not same_episode),
        "contrast_only": int(not same_episode),
        "neither": int(same_episode),
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("enabled", [(False, False), (True, False), (False, True)])
async def test_unconfigured_arm_has_no_paired_business_result(enabled):
    args = await _pair(enabled=enabled)
    pair = compare_dialogs(*args, pivots=(2, 4), include_goals=True)
    goals = pair["paired_goals"]
    assert pair["complete_pairs"] == 2
    assert goals["verified_pairs"] == 0
    assert goals["transitions"] is goals["by_kind"] is goals["binding_hash"] is None
    for check, name in zip(enabled, ("control", "contrast"), strict=True):
        assert goals[name]["verified"] == 2 if check else goals[name] is None


@pytest.mark.asyncio
async def test_reversed_arms_and_missing_seal_rejected():
    left, rows, right, changed = await _pair()
    with pytest.raises(ValueError, match="Unmatched experiment"):
        compare_dialogs(right, changed, left, rows, pivots=(2, 4), include_goals=True)
    right._dialog_goals._sealed.clear()
    with pytest.raises(ValueError, match="Missing terminal"):
        compare_dialogs(left, rows, right, changed, pivots=(2, 4), include_goals=True)
