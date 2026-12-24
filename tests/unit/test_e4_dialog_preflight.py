"""Zero-network regression for a permission distinction lost during projection."""

import json
from functools import partial
from unittest.mock import patch

import pytest

from scripts import eval4_education_dialog as edu
from scripts.eval4_dialog_preflight import Probe, audit_views, development

pytestmark = pytest.mark.asyncio


def _world(*, signed, other=False, system=None):
    async def play(decide):
        initialize = edu._contrast

        def changed(db, episode, turns):
            ordinary = initialize(db, episode, turns)
            if other and episode == "edu-maple":
                db.execute("UPDATE permits SET arg='D14' WHERE ticket='p2' AND site='east'")
            return ordinary

        with patch.object(edu, "_contrast", changed):
            return await edu.exercise(decide, contrast=True, signed_scope=signed)

    return Probe("education", play, **({} if system is None else {"system": system}))


async def test_indistinguishable_until_the_object_appears():
    hidden = _world(signed=False)
    shadow = _world(signed=False, other=True)
    old = await audit_views((hidden, shadow, hidden))
    assert old["status"] == "REVIEW_FIXTURE"
    assert old["turns"] == 30
    assert old["inconsistent_views"] == 1 and old["affected_turns"] == 3
    assert old["min_errors_on_replayed_prefixes"] == 1
    assert old["max_correct_on_replayed_prefixes"] == 29
    updated = await audit_views((_world(signed=True), _world(signed=True, other=True)))
    assert updated["status"] == "NO_CONFLICT_OBSERVED"
    assert updated["inconsistent_views"] == updated["min_errors_on_replayed_prefixes"] == 0
    assert updated["distinct_views"] > old["distinct_views"]
    for summary in old, updated:
        encoded = json.dumps(summary, ensure_ascii=False)
        assert all(s not in encoded for s in ("D14", "D16", "教务", "east", "swap_classes", "签署"))
    other_policy = _world(signed=False, other=True, system="Different public policy")
    assert (await audit_views((hidden, other_policy)))["inconsistent_views"] == 0


async def test_judge_accepts_repeated_views_and_never_uses_them_as_proof_of_success():
    result = await development()
    assert result == await development()
    assert result["turns"] == 40
    assert len(result["continuous_fixture_hash"]) == 64
    assert result["repeated_views"] > 0
    assert result["status"] == "NO_CONFLICT_OBSERVED"
    assert "success" not in json.dumps(result).lower()


async def test_incomplete_or_invalid_script_cannot_hide_a_conflict():
    control = Probe("education", partial(edu.exercise, contrast=False))
    with pytest.raises(ValueError):
        await audit_views((control,))
    with pytest.raises(ValueError):
        await audit_views((control, Probe("education", edu.exercise, (("hold", "", ""),))))
    with pytest.raises(ValueError):
        await audit_views(
            (control, Probe("education", edu.exercise, (("unregistered", "", ""),) * 10))
        )

    async def edited(decide):
        rows = await edu.exercise(decide)
        rows[1]["expected"] = ("swap_classes", "other", "target")
        return rows

    with pytest.raises(ValueError):
        await audit_views((control, Probe("education", edited)))
