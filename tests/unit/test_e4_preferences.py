import csv
import hashlib
import io
import json
from dataclasses import replace
from fractions import Fraction
from itertools import product

import pytest

from packages.evaluation.calibration import preferences as p
from scripts import eval4_judgmentbench as source


def digest(i):
    return f"{i:064x}"


def pairs():
    return [
        p.Preference(digest(t * 9 + r), digest(t), digest(r + 100), "B", ("B", "B", "B", "A"))
        for t, r in product(range(9), range(9))
    ]


def test_evaluators_and_tasks_both_unseen_no_prediction_leak():
    rows = pairs()
    base = p.audit_preferences(rows)
    assert base == p.audit_preferences(rows[::-1])
    assert [group["assignments"] for group in base["groups"].values()] == [36, 18, 18, 9]
    assert base["groups"]["new_both"]["reference_matches"] == 9
    assert base["primary_uncertainty"]["intervals"]["panel_minus_reference"]["ci95"] == [0, 0]
    # Intervene on the human answers of both validation margins.
    changed = [
        replace(row, human="A") if row.task < digest(3) or row.reviewer < digest(103) else row
        for row in rows
    ]
    audit = p.audit_preferences(changed)
    assert audit["fit_curve"] == base["fit_curve"]
    group = audit["groups"]["new_both"]
    assert group["panel_matches"] == 0 and group["automatic"] == 9
    assert group["raw_brier"] == 0.75**2
    assert group["brier_improvement"] < 0
    assert digest(1) not in json.dumps(audit)


def test_empty_cells_ties_and_missing_interval_denominators():
    rows = pairs()
    for i in range(9):
        rows[i] = replace(rows[i], judges=("A", "B", "A", "B"))
    report = p.audit_preferences(rows)
    test = report["groups"]["new_both"]
    assert test["ties"] == 3
    assert test["referred"] == 3
    assert test["panel_conditional"] == 1
    assert test["panel_plan_agreement"] == 2 / 3
    assert test["automatic_coverage"] == 2 / 3
    assert report["primary_by_human_position"]["A"]["automatic_conditional"] is None
    intervals = report["primary_uncertainty"]["intervals"]
    assert 0 < intervals["automatic_conditional"]["defined"] < 2000
    one = [r for r in rows if r.task >= digest(2) and r.reviewer >= digest(102)]
    sparse = [r for r in one if r.task == digest(2) or r.task >= digest(5)]
    test = p.audit_preferences(sparse)
    assert test["primary_uncertainty"]["draws"] == 0
    with pytest.raises(ValueError, match="cohort"):
        p.audit_preferences([r for r in rows if r.task >= digest(3) or r.reviewer >= digest(103)])


def test_weighted_pooling_and_no_decisive_rows():
    r = pairs()[0]
    # Prior contributes one success and one miss per support level.
    bad = replace(r, judges=("A",) * 4)
    assert p._fit([r, r, bad], 4) == {3: Fraction(4, 7), 4: Fraction(4, 7)}
    tied = replace(r, judges=("A", "B"))
    with pytest.raises(ValueError, match="decisive"):
        p._fit([tied], 2)


@pytest.mark.parametrize(
    "changes",
    [
        dict(assignment="bad"),
        dict(human="unknown"),
        dict(judges=("A",) * 3),
        dict(judges=("A", "A", "A", None)),
        dict(assignment=digest(1)),
    ],
)
def test_invalid_mirror_rows(changes):
    rows = pairs()
    rows[0] = replace(rows[0], **changes)
    with pytest.raises(ValueError):
        p.audit_preferences(rows)


def _build(root, source_id, choice="A", swap=False):
    human = source_id == "human"
    folder = (root if human else root / "autograders") / source_id
    folder.mkdir(parents=True, exist_ok=True)
    fields = [
        "task_id",
        "annotator_id" if human else "corresponding_annotator_id",
        "annotation_order",
        "task_slot_order",
        "method_step_order",
        "option_a_output_id",
        "option_b_output_id",
        "preferred_option",
        "preferred_output_id",
        "annotation_id",
        "comment_a",
    ]
    stream = io.StringIO()
    csvout = csv.writer(stream)
    csvout.writerow(fields)
    options = ["sensitive-X", "sensitive-Y"]
    if swap:
        options.reverse()
    csvout.writerow(
        [
            "sensitive-task",
            "sensitive-reviewer",
            7,
            3,
            2,
            *options,
            choice,
            options[choice == "B"],
            "id",
            "private note",
        ]
    )
    raw = stream.getvalue().encode()
    (folder / "annotations_comparative_judgment.csv").write_bytes(raw)
    return hashlib.sha256(raw).hexdigest()


def test_source_checks_hash_roles_positions_and_discards_identifiers(tmp_path, monkeypatch):
    files = {
        s: _build(tmp_path, s, "B" if s == "second" else "A") for s in ["human", "first", "second"]
    }
    monkeypatch.setattr(source, "FILES", files)
    rows = source.load_pairs(tmp_path)
    assert "sensitive" not in repr(rows) and "private" not in repr(rows)
    assert rows[0].judges == ("A", "B")
    swapped = _build(tmp_path, "first", swap=True)
    with pytest.raises(ValueError, match="pinned"):
        source.load_pairs(tmp_path)
    files["first"] = swapped
    with pytest.raises(ValueError, match="Unmatched"):
        source.load_pairs(tmp_path)
