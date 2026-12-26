"""Public audit of the timing cross, without any private holdout."""

import json

import pytest

from scripts.ctx43_panel import digest
from scripts.ctx46_conflict_design import design
from tests.unit.test_ctx46_long_audit import panel as panel  # noqa: F401


@pytest.fixture(autouse=True)
def delivery_flags(panel):
    for row in panel[1]:
        row.update(delivered=True, missing=False, extra=False)


def test_cross_separates_arrival_from_effective_time(panel):
    episodes, rows = panel
    for i, ep in enumerate(episodes):
        previous, step = ep["steps"][2:4]
        a, b, _ = step["updates"]
        a["effective"] = 3
        b["effective"] = 4 if i % 2 else 3
        if i % 4 >= 2:
            previous["updates"].append(step["updates"].pop(0))
    result = design(episodes, rows[::-1], study="ctx46", frozen_digest=digest(episodes))
    assert set(result["overall"]) == {
        "apart_different_time",
        "apart_same_time",
        "together_different_time",
        "together_same_time",
    }
    assert all(block["turns"] == 5 for block in result["overall"].values())
    assert all(block["candidate"]["attempts"] == 15 for block in result["overall"].values())
    assert len(result["by_domain"]) == 5
    assert "private" not in json.dumps(result)


def test_no_data_does_not_imply_no_errors(panel):
    summary = design(*panel, study="ctx46", frozen_digest=digest(panel[0]))["overall"]
    assert summary["together_same_time"]["turns"] == 20
    assert summary["apart_same_time"] == {
        "turns": 0,
        "episodes": 0,
        "baseline": {},
        "candidate": {},
    }


@pytest.mark.parametrize(
    "mode", ["missing", "wrong", "renamed", "duplicate", "malformed", "mismatch", "moved"]
)
def test_reject_incomplete_design(panel, mode):
    episodes, rows = panel
    study = "ctx46"
    expected = digest(episodes)
    if mode == "moved":
        episodes.reverse()
    if mode == "mismatch":
        next(r for r in rows if r["turn"] == 4)["extra"] = True
    if mode == "malformed":
        next(row for row in rows if row["turn"] == 4)["missing"] = "False"
    if mode == "missing":
        rows.pop()
    if mode == "wrong":
        rows[0]["expected_action"] = "unknown"
    if mode == "renamed":
        study = "latest"
    if mode == "duplicate":
        rows[-1] = rows[0]
    with pytest.raises(ValueError):
        design(episodes, rows, study=study, frozen_digest=expected)
