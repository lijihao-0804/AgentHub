"""Synthetic data only. No download, snapshot cache or personal records."""

import hashlib
import io
import json
from pathlib import Path
from random import Random
from types import SimpleNamespace

import pytest

from scripts import eval4_studentbench as sb

_SESSION = "grading_id,review_subject_id,human_reviewer_anon_id,lesson_plan_a_id,lesson_plan_b_id\n"
_GRADE = (
    "grading_id,rubric_question_id,lesson_plan_a_rating,lesson_plan_b_rating,preference_score\n"
)
_S = """e1,pre_private,r_private,lesson_x,lesson_y
e2,pre_private,r_private,lesson_y,lesson_x
e3,pre_private,r_two,lesson_y,lesson_x
"""
_G = """e1,answer_key_accuracy,5,3,-2
e1,other,1,1,1
e2,answer_key_accuracy,4,4,0
e3,answer_key_accuracy,5,3,2
"""


def _inputs(s=_S, g=_G):
    return (_SESSION + s).encode(), (_GRADE + g).encode()


def _pin(monkeypatch, pair):
    monkeypatch.setattr(
        sb,
        "_FILES",
        {
            key: (len(value), hashlib.sha256(value).hexdigest())
            for key, value in zip((sb.SESSIONS, sb.GRADES), pair, strict=True)
        },
    )


def test_local_snapshot_joins_randomized_sides_and_only_exports_human(monkeypatch):
    pair = _inputs()
    _pin(monkeypatch, pair)

    class MemoryPath(type(Path())):
        def is_file(self):
            return self.name in files

        def is_symlink(self):
            return False

        def is_junction(self):
            return False

        def stat(self):
            return SimpleNamespace(st_size=len(files[self.name]))

        def open(self, mode):
            assert self.parent == root / sb.DIRECTORY and mode == "rb"
            return io.BytesIO(files[self.name])

    root = MemoryPath("synthetic")
    files = dict(zip((sb.SESSIONS, sb.GRADES), pair, strict=True))
    result = sb.analyze(root)
    assert result["pass_scores"] == [4, 5]
    assert result["counts"] == {
        "reviews": 3,
        "pretests": 1,
        "plans": 2,
        "reviewers": 2,
        "raw_ratings": 6,
        "distinct_reviewer_items": 4,
        "excess_repeat_ratings": 2,
        "different_absolute_scores": 2,
        "excluded_binary_conflicts": 1,
        "zero_vote_items": 0,
        "single_vote_items": 1,
        "items_by_panel_size": {"1": 1, "2": 1},
    }
    human = result["human"]
    assert (human["items"], human["votes"], human["families"]) == (1, 2, 1)
    assert human["human_pairwise_agreement"] == 0
    assert human["item_weighted_kappa"] == -1
    # The only available pair disagrees, so expected and observed discord both equal 1.
    assert human["krippendorff_alpha"] == 0
    assert human["bootstrap"]["draws"] == 0
    assert all(v["ci95"] is None for v in human["bootstrap"]["intervals"].values())
    encoded = json.dumps(result, allow_nan=False)
    for marker in ("lesson_", "private", "model", "coverage", "judged", "missing", "hash"):
        assert marker not in encoded
    files[sb.GRADES] = pair[1].replace(b",5,3,", b",4,3,")
    with pytest.raises(ValueError):
        sb.analyze(root)
    del files[sb.GRADES]
    with pytest.raises(ValueError):
        sb.analyze(root)


def test_only_singletons_and_all_conflicted_are_reported():
    rows, counts = sb._panels(*_inputs(_S.splitlines()[0], _G.splitlines()[0]))
    assert not rows and counts["single_vote_items"] == 2
    # Two same-side and one opposite rating for each plan. No majority shortcut.
    pair = _inputs(_S.replace("r_two", "r_private"), _G.replace("4,4,0", "4,3,0"))
    rows, counts = sb._panels(*pair)
    assert counts["zero_vote_items"] == 2 and counts["excluded_binary_conflicts"] == 2
    assert sb._human(rows) is None


def test_unequal_panels_family_resampling_and_order_invariance():
    # Pretest 1 has two panels (PP, RR). Pretest 2 has one (PPR) and three singletons.
    s = """1,F1,r1,x,y
2,F1,r2,y,x
3,F2,r1,z,u
4,F2,r2,v,z
5,F2,r3,z,w
"""
    g = """1,answer_key_accuracy,4,3,0
2,answer_key_accuracy,1,5,1
3,answer_key_accuracy,4,5,0
4,answer_key_accuracy,2,5,1
5,answer_key_accuracy,3,5,1
"""
    rows, counts = sb._panels(*_inputs(s, g))
    assert counts["single_vote_items"] == 3
    result = sb._human(rows)
    reversed_rows, _ = sb._panels(*_inputs(s, "\n".join(reversed(g.splitlines()))))
    assert result == sb._human(reversed_rows)
    assert (result["items"], result["votes"], result["families"]) == (3, 7, 2)
    assert result["human_pairwise_agreement"] == pytest.approx(7 / 9)
    assert result["human_pairwise_disagreement"] == pytest.approx(2 / 9)
    assert result["mixed_item_rate"] == pytest.approx(1 / 3)
    assert result["item_weighted_kappa"] == pytest.approx(1 - (2 / 9) / (2 * 5 / 9 * 4 / 9))
    assert result["krippendorff_alpha"] == pytest.approx(0.5)
    intervals = result["bootstrap"]["intervals"]
    assert intervals["item_weighted_kappa"]["ci95"] == pytest.approx([-0.5, 1])
    assert intervals["human_pairwise_disagreement"]["ci95"] == pytest.approx([0, 2 / 3])
    assert intervals["mixed_item_rate"]["ci95"] == [0, 1]


def test_constant_and_undefined_draws():
    rows = [
        {"item_hash": f"{i:064x}", "family_hash": f"{i:064x}", "votes": ["PASS"] * 2}
        for i in (1, 2)
    ]
    result = sb._human(rows)
    assert result["krippendorff_alpha"] is result["item_weighted_kappa"] is None
    assert result["bootstrap"]["intervals"]["item_weighted_kappa"]["ci95"] is None
    rows[0]["votes"] = ["REJECT"] * 2
    boot = sb._human(rows)["bootstrap"]
    rng = Random(7)
    valid = sum((rng.random() < 0.5) != (rng.random() < 0.5) for _ in range(2000))
    for key in ("item_weighted_kappa", "krippendorff_alpha"):
        assert boot["intervals"][key]["defined_draws"] == valid
        assert boot["intervals"][key]["ci95"] == [1, 1]


@pytest.mark.parametrize(
    "s,g",
    [
        (_S + _S, _G),
        (_S, _G + _G),
        (_S, ""),
        (_S, _G.replace("e3", "unknown")),
        (_S.replace("lesson_x", "lesson_y"), _G),
        (_S.replace("pre_private", "other", 1), _G),
        (_S.replace("r_private", ""), _G),
        (_S.replace("r_private", "  "), _G),
        (_S, _G.replace(",5,", ",4.0,")),
        (_S, _G.replace(",3,", ",6,")),
        (_S, _G.replace(",3,", ",0,")),
        (_S, _G.replace(",3,", ",,")),
        (_S, _G.replace(",3,", ",４,")),
        (_S, _G.replace(",3,", ",3,extra,")),
        ("", ""),
    ],
)
def test_invalid_join_and_scores_fail_closed(s, g):
    with pytest.raises(ValueError, match="Invalid StudentBench input"):
        sb._panels(*_inputs(s, g))


@pytest.mark.parametrize("index", [0, 1])
def test_byte_drift_rejected_before_decoding(monkeypatch, index):
    data = list(_inputs())
    _pin(monkeypatch, data)
    data[index] = b"\xff" + data[index][1:]
    with pytest.raises(ValueError, match="Invalid StudentBench input"):
        sb.analyze_bytes(*data)


def test_unverified_or_remote_source_rejected():
    with pytest.raises(ValueError):
        sb.analyze_bytes(*_inputs())
    with pytest.raises(ValueError):
        sb.analyze(Path("//not-a-real-host/share"))


def test_duplicate_header_and_truncated_row_rejected():
    sessions, grades = _inputs()
    for invalid in (
        grades.replace(b"preference_score", b"lesson_plan_a_rating"),
        grades.replace(b",3,-2", b",3"),
        grades.replace(b"lesson_plan_b_rating", b"wrong_column"),
    ):
        with pytest.raises(ValueError):
            sb._panels(sessions, invalid)


def test_flipping_every_display_side_preserves_panels():
    rows, counts = sb._panels(*_inputs())
    flipped_s = (
        _S.replace("lesson_x", "tmp").replace("lesson_y", "lesson_x").replace("tmp", "lesson_y")
    )
    flipped_g = _G.replace("5,3", "3,5")
    assert sb._panels(*_inputs(flipped_s, flipped_g)) == (rows, counts)
