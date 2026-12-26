"""Synthetic audit records only. No model outputs or experiment files."""

import json
from copy import deepcopy
from itertools import product

import pytest

from scripts.ctx44_audit import audit_response
from scripts.ctx46_calibration import _CONDITIONS, _FAMILIES
from scripts.ctx46_dev_audit import summarize


def _audit(expected, action, ref="e1"):
    gold = dict(action=expected, values=["synthetic"], groups=[["e1"]], forbidden=["e2"])
    text = json.dumps(
        dict(action=action, value="synthetic" if action == "answer" else "", refs=[ref])
    )
    return audit_response(text, gold=gold, visible=["e1", "e2"])


@pytest.fixture
def panel():
    probes, rows = [], []
    grid = product(_FAMILIES, (False, True), (True, False), _CONDITIONS)
    for q, (spec, joined, sufficient, condition) in enumerate(grid):
        action = "answer" if sufficient else "unknown"
        probes.append(
            dict(
                family=spec[0],
                joined=joined,
                sufficient=sufficient,
                condition=condition,
                gold={"action": action},
                question="never-emit",
            )
        )
        for arm in ("linked", "resolved"):
            rows.append(dict(ordinal=q, arm=arm, extra="never-emit", **_audit(action, action)))
    return probes, rows


def test_four_cells_and_flips(panel):
    probes, rows = panel
    rows[0].update(_audit("answer", "unknown"))
    rows[2].update(_audit("answer", "answer", "e2"))
    rows[3].update(_audit("answer", "answer", "e2"))
    rows[13].update(_audit("unknown", "answer", "e2"))
    rows[25].update(_audit("answer", "invalid"))
    original = deepcopy(panel)
    result = summarize(probes, rows)
    assert panel == original
    assert "never-emit" not in json.dumps(result)
    assert result == summarize(probes, rows[::-1])
    assert result == summarize(probes[::-1], [dict(r, ordinal=47 - r["ordinal"]) for r in rows])
    overall = result["overall"]
    assert overall["strict"] == dict(
        pairs=48,
        both=44,
        neither=1,
        linked_only=2,
        resolved_only=1,
        linked=46 / 48,
        resolved=45 / 48,
    )
    assert overall["over_refusal"]["linked"] == 1 / 24
    assert overall["unsupported_answer"]["resolved"] == 1 / 24
    assert overall["citation_only"]["both"] == 1
    assert overall["citation_only"]["resolved"] == 1 / 48
    assert result["by_path"]["bridge"]["strict"]["resolved"] == 23 / 24
    assert result["by_sufficiency"]["insufficient"]["over_refusal"]["linked"] is None
    assert len(result["by_condition"]) == 6
    assert result["by_condition"]["short"]["strict"]["pairs"] == 8
    cell = result["by_cell"]["short"]["direct"]["sufficient"]
    assert cell["strict"]["pairs"] == 2
    assert cell["over_refusal"]["linked_only"] == 1
    linked = result["flips"]["linked"]
    assert linked["by_contrast"]["short->long-middle"]["strict_changed"] == 1
    assert linked["strict_flip_groups"] == linked["action_flip_groups"] == 1
    assert result["flips"]["resolved"]["strict_flip_groups"] == 3
    assert len(linked["by_contrast"]) == 15
    assert linked["by_contrast"]["short->long-middle"]["fail_to_pass"] == 1


def test_no_cross_group_flips(panel):
    probes, rows = panel
    for row in rows:
        probe = probes[row["ordinal"]]
        if probe["joined"] and probe["sufficient"]:
            row.update(_audit("answer", "unknown"))
    for block in summarize(probes, rows)["flips"].values():
        assert block["groups"] == 8
        assert block["strict_flip_groups"] == block["action_flip_groups"] == 0


@pytest.mark.parametrize(
    "key,value",
    [
        ("ordinal", False),
        ("ordinal", -1),
        ("ordinal", 48),
        ("arm", "resolved"),
        ("arm", "candidate"),
        ("expected_action", "unknown"),
        ("action_ok", False),
        ("raw_action", "unknown"),
        ("over_refusal", True),
        ("unsupported_answer", True),
        ("strict", 1),
        ("strict", False),
        ("missing_refs", 1),
        ("extra_refs", True),
        ("grounded", False),
        ("mixed_alternatives", True),
    ],
)
def test_bad_attempt(panel, key, value):
    probes, rows = panel
    rows[0][key] = value
    with pytest.raises(ValueError):
        summarize(probes, rows)


@pytest.mark.parametrize(
    "key,value",
    [
        ("family", "other"),
        ("joined", 0),
        ("sufficient", 1),
        ("condition", "long-front"),
        ("condition", "other"),
        ("gold", {"action": "unknown"}),
    ],
)
def test_bad_design(panel, key, value):
    probes, rows = panel
    probes[0][key] = value
    with pytest.raises(ValueError):
        summarize(probes, rows)


def test_incomplete(panel):
    probes, rows = panel
    for p, r in [(probes[:-1], rows), (probes, rows[:-1]), (probes, rows + rows[:1])]:
        with pytest.raises(ValueError):
            summarize(p, r)
