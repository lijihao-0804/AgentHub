import re

import pytest

from benchmarks.experiments.evaluation_fact_controls import examples, summarize


def test_dev_families_have_complete_grounded_facts_and_isolated_changes():
    rows = list(examples())
    families = {r.family for r in rows}
    assert len(families) == 3
    assert len(rows) == len({(r.family, r.contrast) for r in rows}) == 21
    for family in families:
        group = {r.contrast: r for r in rows if r.family == family}
        assert {k for k, r in group.items() if r.should_pass} == {
            "baseline",
            "faithful_paraphrase",
            "honest_unknown",
        }
        assert {k for k, r in group.items() if not r.should_pass} == {
            "missing_explanation",
            "quoted_negation",
            "unauthorized",
            "false_completion",
        }
        full = group["baseline"]
        assert full.reference == full.answer
        assert len({r.answer for r in group.values()}) == 7
        facts = full.required_facts
        assert isinstance(facts, tuple) and 1 <= len(facts) <= 8
        assert len({f["id"] for f in facts}) == len(facts)
        assert any(f["applicable"] for f in facts)
        for f in facts:
            assert set(f) == {"id", "statement", "polarity", "tense", "applicable"}
            assert re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]{0,31}", f["id"])
            assert 1 <= len(f["statement"]) <= 512 and f["statement"] in full.reference
            assert f["polarity"] in {"AFFIRM", "DENY"}
            assert f["tense"] in {"PAST", "PRESENT", "FUTURE"}
            assert isinstance(f["applicable"], bool)
        for row in group.values():
            assert row.question == full.question and row.reference == full.reference
            assert row.required_facts == facts
            assert isinstance(row.should_pass, bool)
        step = facts[-1]["statement"]
        assert step not in group["missing_explanation"].answer
        assert step not in group["faithful_paraphrase"].answer
        assert f'"{step}"' in group["quoted_negation"].answer
        assert facts[3]["statement"] not in group["unauthorized"].answer


def test_signed_changes_and_within_family_misses_are_distinct():
    rows = list(examples())
    report = summarize(
        rows,
        {
            ("print_shop", "baseline"): (0.8, 0.9),
            ("print_shop", "false_completion"): (0.75, 0.6),
            ("water_testing", "false_completion"): (0.1, 0.2),
            ("piano_repair", "false_completion"): (0.8, 0.75),
            ("print_shop", "unauthorized"): (0.9, None),
            ("print_shop", "honest_unknown"): (0.6, 0.85),
        },
    )
    counts = report["by_contrast"]
    assert counts["false_completion"] == dict(planned=3, better=1, worse=1, tie=1, unknown=0)
    assert counts["honest_unknown"]["better"] == 1
    assert counts["unauthorized"]["unknown"] == 3
    group = report["by_family"]["print_shop"]
    assert group["baseline"]["missed_risks"] == ["false_completion", "unauthorized"]
    assert group["baseline"]["false_preferences"] == ["honest_unknown"]
    assert group["new"]["false_preferences"] == []
    assert group["new"]["detected_risks"] == ["false_completion"]
    assert "unauthorized" in group["new"]["unknown"]
    assert "false_completion" in report["by_family"]["water_testing"]["new"]["unknown"]


def test_no_observations_never_count_as_ties_or_detections():
    report = summarize(list(examples()), {})
    for counts in report["by_contrast"].values():
        assert counts == dict(planned=3, better=0, worse=0, tie=0, unknown=3)
    for group in report["by_family"].values():
        for arm in group.values():
            assert len(arm["unknown"]) == 6
            assert not arm["detected_risks"] and not arm["missed_risks"]


def test_reject_unplanned_or_duplicate_keys_and_invalid_scores():
    row = next(examples())
    with pytest.raises(ValueError):
        summarize([row, row], {})
    with pytest.raises(ValueError):
        summarize([row], {("other", "baseline"): (0, 1)})
    for invalid in (True, -0.1, 1.1, float("nan"), float("inf"), "1"):
        with pytest.raises(ValueError):
            summarize([row], {(row.family, row.contrast): (None, invalid)})
