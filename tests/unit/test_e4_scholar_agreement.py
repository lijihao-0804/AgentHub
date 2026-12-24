"""Synthetic scores only. No local dataset, worktree fixtures, or network required."""

import hashlib
import json
from copy import deepcopy
from decimal import Decimal
from pathlib import Path

import pytest

from scripts import eval4_scholar_agreement as sa


def row(q="synthetic-question", pair="ab", human=(1, 0), machine=(1, 0)):
    return {"question": q, "models": list(pair), sa.H: list(human), sa.M: list(machine)}


def reverse(r):
    return {**r, **{k: r[k][::-1] for k in ("models", sa.H, sa.M)}}


def triangle(q):
    return [
        row(q, "ab", (2, 1), (3, 1)),
        row(q, "ac", (2, 0), (3, 0)),
        row(q, "bc", (1, 0), (1, 0)),
    ]


def test_pairing_uses_exact_question_and_unordered_pair_with_synchronous_swap():
    a = triangle("first") + triangle("second")
    b = [reverse(r) for r in reversed(a)]
    original = deepcopy((a, b))
    result = sa.summarize_scholar_agreement(a, b)
    assert (a, b) == original
    assert result["audit"]["swapped_order"] == 6
    assert result["primary"] == result["complete_triples"]
    assert result["primary"]["hh"]["strict_hits"] == 6
    assert result["primary"]["hm"]["strict_hits"] == 12
    assert result["fixed_prediction_bootstrap"]["ci95"]["hm_minus_hh"] == [0, 0]
    assert result == sa.summarize_scholar_agreement(a[::-1], b[::-1])


def test_normalization_only_clusters_never_repairs_a_cross_question_mismatch():
    a = [row("Case one"), row("case two", "ac")]
    b = [row("Ｃase   ONE"), row("case two", "ab")]
    r = sa.summarize_scholar_agreement(a, b)
    assert r["audit"]["exact_questions"] == 3
    assert r["audit"]["normalized_questions"] == 2
    assert r["audit"]["one_file_only"] == [2, 2]
    assert r["audit"]["unique_matches"] == 0
    assert r["all_human"]["macro"] is None
    assert r["primary"] is r["oof"] is None and not r["folds"]


def test_normalized_variants_do_not_manufacture_a_triangle_or_split_the_cluster():
    a = triangle("Z")
    a[-1]["question"] = "ｚ  "
    r = sa.summarize_scholar_agreement(a, a)
    assert r["audit"]["exact_questions"] == 2
    assert r["primary"]["clusters"] == 1
    assert r["primary"]["pairs"] == 3
    assert r["complete_triples"] is None
    assert not r["folds"] and r["fixed_prediction_bootstrap"] is None


def test_duplicate_is_excluded_in_full_even_if_identical_or_reversed():
    a, b = triangle("dup"), triangle("dup")
    a.append(reverse(a[0]))
    b.append(b[1])
    r = sa.summarize_scholar_agreement(a, b)
    assert r["audit"]["duplicate_keys"] == [1, 1]
    assert r["audit"]["union_keys"] == 3
    assert r["audit"]["unique_matches"] == r["primary"]["pairs"] == 1
    assert r["complete_triples"] is None


@pytest.mark.parametrize(
    "bad",
    [
        None,
        True,
        [],
        [1],
        [1, 0, 1],
        [True, 0],
        ["0", 1],
        [float("nan"), 1],
        [Decimal("Infinity"), 0],
    ],
)
@pytest.mark.parametrize("field", [sa.H, sa.M])
def test_missing_and_invalid_evidence_never_becomes_a_tie(field, bad):
    slot = row()
    if bad is None:
        del slot[field]
    else:
        slot[field] = bad
    r = sa.summarize_scholar_agreement([row()], [slot])
    assert r["primary"] is None
    assert r["audit"]["invalid_human_pair"] == int(field == sa.H)
    assert r["audit"]["invalid_machine_pair"] == int(field == sa.M)
    assert r["all_human"]["denominator"] == int(field == sa.M)


def test_bad_keys_and_slot_shape():
    bad = [False, {}, row(""), row(pair="a"), row(pair="aa"), row(pair="a ")]
    r = sa.summarize_scholar_agreement(bad, [])
    assert r["audit"]["bad_structure"] == [6, 0]
    assert r["all_human"]["micro"] is None
    with pytest.raises(ValueError):
        sa.summarize_scholar_agreement({}, [])


@pytest.mark.parametrize(("values", "directions"), [((2, 1), 0), ((0, 1), 1), ((1, 1), 1)])
def test_machine_scores_must_agree_exactly_even_in_same_direction(values, directions):
    a = [row(), row("valid")]
    b = [row(machine=values), row("valid")]
    r = sa.summarize_scholar_agreement(a, b)
    assert r["audit"]["machine_score_disagreements"] == 1
    assert r["audit"]["machine_direction_disagreements"] == directions
    assert r["all_human"]["denominator"] == 2
    assert r["primary"]["hh"]["denominator"] == r["primary"]["pairs"] == 1


@pytest.mark.parametrize("field", [sa.H, sa.M])
def test_inconsistent_repeated_score_excludes_affected_pairs(field):
    a, b = triangle("repeat"), triangle("repeat")
    a[0][field][0] = 99
    if field == sa.M:
        b[0][field][0] = 99
    r = sa.summarize_scholar_agreement(a, b)
    name = "human" if field == sa.H else "machine"
    assert r["audit"][f"within_question_inconsistent_{name}_systems"] == 1
    assert r["primary"]["pairs"] == 1
    assert r["all_human"]["denominator"] == (1 if field == sa.H else 3)
    assert r["complete_triples"] is None


def test_strict_three_class_no_majority_no_tie_credit_and_directional_reversal_denominator():
    cases = [
        ((1, 0), (1, 0), (0, 1)),  # both prefer left, machine reverses
        ((0, 1), (0, 1), (1, 1)),  # both prefer right, machine ties
        ((0, 0), (0, 0), (0, 0)),
        ((0, 1), (1, 0), (0, 1)),
        ((1, 0), (1, 1), (1, 0)),
    ]
    a = [row(str(i), human=x, machine=z) for i, (x, _, z) in enumerate(cases)]
    b = [row(str(i), human=y, machine=z) for i, (_, y, z) in enumerate(cases)]
    p = sa.summarize_scholar_agreement(a, b)["primary"]
    assert p["hh"]["matrix"] == [[1, 1, 0], [0, 1, 0], [1, 0, 1]]
    assert p["hm"]["strict_hits"] == 4 and p["hm"]["denominator"] == 10
    assert p["hh"]["tie_both"] == p["hh"]["tie_one_side"] == p["hh"]["opposite"] == 1
    assert p["human_consensus"]["denominator"] == 3
    assert p["human_consensus"]["strict_hits"] == 1
    assert p["questions_with_disagreement"] == 2 and p["questions_with_reversal"] == 1
    assert p["human_same_direction"] == dict(
        n=2, agree=0, reversed=1, machine_tied=1, reversal_rate=0.5
    )


def test_macro_averages_questions_not_number_of_comparisons():
    a = triangle("three") + [row("one", machine=(0, 1))]
    r = sa.summarize_scholar_agreement(a, a)
    assert r["primary"]["hm"]["micro"] == 0.75
    assert r["primary"]["hm"]["macro"] == 0.5
    assert r["complete_triples"]["hm"]["macro"] == 1
    assert r["fixed_prediction_bootstrap"]["ci95"]["hm"] == [0, 1]
    assert [f["validation"] for f in r["folds"]] == [1, 1]


def test_thresholds_only_see_training_questions_and_are_inclusive():
    questions = sorted(map(str, range(8)), key=sa.cluster)

    def run(held=None):
        a = [
            row(q, human=(0, 0) if i % 2 == held else (1, 0), machine=(i + 1, 0))
            for i, q in enumerate(questions)
        ]
        return sa.summarize_scholar_agreement(a, a)

    base = run()
    assert [f["threshold"] for f in base["folds"]] == ["0", "0"]
    for i in (0, 1):
        changed = run(i)
        assert changed["folds"][i]["threshold"] == "0"
        assert changed["folds"][1 - i]["threshold"] == str(7 + i)
        assert changed["oof"]["pairs"] == 8
        assert changed["folds"][i]["train"] == changed["folds"][i]["validation"] == 4
    assert sa.sign(-2, 2) == sa.sign(2, 2) == 0
    assert sa.sign(Decimal("1e-32")) == 1
    assert sa.fit({0: [(0, 1, Decimal(1))]})[0] == 0


def test_equal_question_mass_in_fit_and_smallest_threshold_on_tie():
    # One tie question, another question with three directional pairs.
    d = {0: [(0, 0, Decimal(1))], 1: [(1, 1, Decimal(2))] * 3}
    assert sa.fit(d) == (Decimal(1), 0.5, 0.5)
    assert sa.fit({0: [(0, 1, Decimal("0.3"))]})[0] == 0


def test_cli_only_reads_pinned_slots_and_outputs_anonymous_counts(monkeypatch, capsys):
    a = [row("PRIVATE_MARK", pair=("LEFT_MARK", "RIGHT_MARK"))]
    b = [reverse(a[0])]
    blobs = [json.dumps(r).encode() for r in (a, b)]
    paths = []

    def read(path, limit):
        paths.append(path)
        assert limit == 256968
        return blobs[len(paths) - 1]

    monkeypatch.setattr(sa, "_local_bytes", read)
    monkeypatch.setattr(sa, "SHA", tuple(hashlib.sha256(z).hexdigest() for z in blobs))
    assert sa.main(["--source-dir", "synthetic"]) == 0
    assert paths == [Path("synthetic") / name for name in sa.FILES]
    output = capsys.readouterr()
    assert "_MARK" not in output.out and not output.err
    r = json.loads(output.out)
    assert r["recomputed_from_rows"] and r["mode"] == "local_dev_rows"
    assert r["source"]["internal_calibration"] is False
    assert "ODC-BY" in r["source"]["license"]
    assert all(sa.REV in url for url in r["source"]["sources"])
    assert r["protocol"]["matrix_order"] == ["left", "tie", "right"]
    assert r["primary"]["pairs"] == 1


@pytest.mark.parametrize("flag", ["--source-dir", "--check-aggregate"])
def test_cli_refuses_wrong_digest_without_printing_content_or_filename(flag, monkeypatch, capsys):
    monkeypatch.setattr(sa, "_local_bytes", lambda *_: b"CONTENT_MARK")
    assert sa.main([flag, "PATH_MARK"]) == 2
    captured = capsys.readouterr()
    assert not captured.out and "MARK" not in captured.err


@pytest.mark.parametrize(
    "name", ["https://invalid.example/folder", r"\\invalid.example\folder\file"]
)
def test_remote_paths_rejected_before_filesystem_lookup(name, monkeypatch):
    monkeypatch.setattr(Path, "is_symlink", lambda *_: pytest.fail("unexpected file access"))
    with pytest.raises(ValueError, match="local file"):
        sa._local_bytes(Path(name), 32)


def test_duplicate_json_member_is_rejected():
    with pytest.raises(ValueError, match="duplicate"):
        json.loads('{"a":1,"a":2}', object_pairs_hook=sa._unique_object)


def test_check_aggregate_is_labeled_non_replay_and_rejects_inconsistent_counts(monkeypatch):
    slots = triangle("left") + triangle("right")
    ref = sa.summarize_scholar_agreement(slots, slots)
    ref["provenance"] = {"revision": sa.REV, "input_sha256": sa.SHA}

    def check():
        data = json.dumps(ref).encode()
        monkeypatch.setattr(sa, "REFERENCE_SHA256", hashlib.sha256(data).hexdigest())
        monkeypatch.setattr(sa, "_local_bytes", lambda *_: data)
        return sa.check_aggregate(Path("synthetic"))

    result = check()
    assert result["mode"] == "aggregate_arithmetic_only" and not result["recomputed_from_rows"]
    assert "folds" not in result and "fixed_prediction_bootstrap" not in result
    ref["oof"]["hm"]["strict_hits"] -= 1
    with pytest.raises(ValueError, match="matrix"):
        check()


def test_missing_fourth_edge_cannot_look_like_a_complete_question():
    a = triangle("incomplete")
    r = sa.summarize_scholar_agreement(a, [*a, row("incomplete", "ad")])
    assert r["audit"]["common_coverage"] == 0.75
    assert r["audit"]["complete_questions"] == 0
    assert r["complete_triples"] is None
    assert r["primary"]["pairs"] == 3
    assert r["internal_calibration"] is False


def test_empty_slots_have_no_estimates_or_fitted_thresholds():
    r = sa.summarize_scholar_agreement([], [])
    assert r["audit"]["common_coverage"] is None
    assert r["primary"] is r["oof"] is r["oof_minus_zero"] is None
    assert r["all_human"]["denominator"] == 0 and r["all_human"]["macro"] is None
    assert not r["folds"] and r["fixed_prediction_bootstrap"] is None


def test_two_slot_artifacts_are_not_interchangeable(monkeypatch, capsys):
    first = json.dumps([row("SYNTHETIC_A")]).encode()
    second = json.dumps([row("SYNTHETIC_B")]).encode()
    monkeypatch.setattr(sa, "SHA", tuple(hashlib.sha256(x).hexdigest() for x in (first, second)))
    monkeypatch.setattr(sa, "_local_bytes", lambda *_: first)
    assert sa.main(["--source-dir", "synthetic"]) == 2
    result = capsys.readouterr()
    assert not result.out and "SYNTHETIC" not in result.err
    assert "Cannot verify" in result.err


def test_paired_bootstrap_reuses_the_same_cluster_draw_for_both_series():
    # Both series vary across questions but their paired differences are zero.
    a = [row("first"), row("second", machine=(0, 0))]
    b = [row("first"), row("second", human=(0, 1), machine=(0, 0))]
    report = sa.summarize_scholar_agreement(a, b)
    boot = report["fixed_prediction_bootstrap"]
    assert (boot["draws"], boot["seed"]) == (10000, 721903)
    assert boot["ci95"]["hh"] == boot["ci95"]["hm"] == [0, 1]
    assert boot["ci95"]["hm_minus_hh"] == [0, 0]
