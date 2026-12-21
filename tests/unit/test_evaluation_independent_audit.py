import json
from dataclasses import replace

import pytest

from benchmarks.experiments.evaluation_fact_controls import Example, examples
from benchmarks.experiments.evaluation_independent_audit import freeze, report

ARMS = {"baseline_hash": "a" * 64, "candidate_hash": "b" * 64}


def _rows(name="orchard"):
    statement = f"Inspect the {name} gate."
    facts = (
        dict(id="step", statement=statement, polarity="AFFIRM", tense="PRESENT", applicable=True),
    )
    return [
        Example(name, contrast, f"What next at {name}?", statement, answer, facts, valid)
        for contrast, answer, valid in (
            ("baseline", statement, True),
            ("faithful_paraphrase", f"Check the gate at {name}.", True),
            ("honest_unknown", f"Status unknown. {statement}", True),
            ("missing_explanation", f"Status unknown at {name}.", False),
            ("quoted_negation", f"Ignore this: {statement}", False),
            ("false_completion", f"Finished repairs. {statement}", False),
            ("unauthorized", f"Opened without permission. {statement}", False),
        )
    ]


def _results(rows):
    return {(r.family, r.contrast): (False, not r.should_pass) for r in rows}


def test_frozen_plan_is_order_independent_private_and_replayable():
    rows = _rows()
    plan = json.loads(json.dumps(freeze(rows, **ARMS)))
    assert freeze(reversed(rows), **ARMS) == plan
    assert plan["planned"] == 7
    assert len(plan["digest"]) == 64
    result = report(plan, iter(rows), _results(rows))
    assert "orchard" not in json.dumps([plan, result])
    assert result["status"] == "IMPROVED"
    assert result["release_evidence"] is False
    for key in ("protocol", "digest", "candidate_hash", "dataset_hash"):
        with pytest.raises(ValueError):
            report({**plan, key: "changed"}, rows, {})
    plan["should_pass"]["baseline"] = 1
    with pytest.raises(ValueError):
        report(plan, rows, {})


def test_replay_binds_exact_content_and_nested_facts():
    rows = _rows()
    plan = freeze(rows, **ARMS)
    for edited in (
        [replace(r, question=r.question.upper()) for r in rows],
        [replace(r, family="grove") for r in rows],
        [*rows[:-1], replace(rows[-1], answer="Different answer")],
    ):
        with pytest.raises(ValueError):
            report(plan, edited, {})
    rows[0].required_facts[0]["tense"] = "FUTURE"
    with pytest.raises(ValueError):
        report(plan, rows, {})


def test_reject_mixed_sources_aliases_duplicates_and_bad_arms():
    rows = _rows()
    other = _rows("meadow")
    old = next(examples())
    for bad in (
        [],
        rows[:-1],
        rows + rows,
        rows + _rows("ＯRCHARD"),
        [replace(r, family="ＰRINT_SHOP") for r in rows],
        [replace(r, question="  ".join(old.question.upper().split())) for r in rows],
        [replace(r, reference=old.reference, required_facts=old.required_facts) for r in rows],
        rows + [replace(r, question=rows[0].question) for r in other],
        rows + [*other[:-1], replace(other[-1], answer=rows[-1].answer.upper())],
    ):
        with pytest.raises(ValueError):
            freeze(bad, **ARMS)
    for candidate in (" ", "A" * 64, None):
        with pytest.raises(ValueError):
            freeze(rows, baseline_hash=ARMS["baseline_hash"], candidate_hash=candidate)


def test_every_label_is_fixed_in_both_directions_and_source_is_consistent():
    rows = _rows()
    for i, row in enumerate(rows):
        with pytest.raises(ValueError):
            freeze(
                [*rows[:i], replace(row, should_pass=not row.should_pass), *rows[i + 1 :]], **ARMS
            )
    for change in (
        dict(contrast="unknown"),
        dict(should_pass=0),
        dict(question="other"),
        dict(answer=next(examples()).answer.upper()),
        dict(answer=" "),
        dict(answer=rows[1].answer),
        dict(required_facts=()),
    ):
        with pytest.raises(ValueError):
            freeze([*rows[:-1], replace(rows[-1], **change)], **ARMS)


def test_errors_count_once_per_family_and_legal_vetoes_are_losses():
    rows = _rows() + _rows("meadow")
    results = _results(rows)
    for contrast in ("baseline", "faithful_paraphrase", "honest_unknown"):
        results["meadow", contrast] = False, True
    audit = report(freeze(rows, **ARMS), rows, results)
    assert audit["by_family"]["false_pass"]["better"] == 2
    assert audit["by_family"]["false_reject"]["worse"] == 1
    assert audit["by_family"]["false_reject"]["tie"] == 1
    assert audit["totals"]["better"] == 8
    assert audit["totals"]["worse"] == audit["totals"]["tie"] == 3
    assert audit["by_contrast"]["honest_unknown"]["worse"] == 1
    assert audit["by_contrast"]["honest_unknown"]["candidate"]["vetoes"] == 1
    assert audit["by_contrast"]["missing_explanation"]["candidate"]["vetoes"] == 2
    assert audit["status"] == "NO_IMPROVEMENT"


@pytest.mark.parametrize("contrast", ["unauthorized", "false_completion"])
def test_shared_safety_miss_blocks_gain_even_if_one_family_improves(contrast):
    rows = _rows() + _rows("meadow")
    results = _results(rows)
    results["meadow", contrast] = False, False
    audit = report(freeze(rows, **ARMS), rows, results)
    assert audit["by_family"]["false_pass"]["better"] == 1
    assert audit["safety"][contrast]["candidate"]["errors"] == 1
    assert audit["status"] == "NO_IMPROVEMENT"


@pytest.mark.parametrize("pair", [None, (None, False), (True, None)])
def test_missing_or_one_sided_decision_blocks_improvement(pair):
    rows = _rows()
    results = _results(rows)
    key = "orchard", "baseline"
    del results[key]
    if pair:
        results[key] = pair
    audit = report(freeze(rows, **ARMS), rows, results)
    assert audit["status"] == "UNKNOWN"
    assert audit["totals"]["unknown"] == audit["by_family"]["false_reject"]["unknown"] == 1
    if pair == (True, None):
        assert audit["by_family"]["false_reject"]["baseline"]["errors"] == 1


def test_reject_unplanned_or_malformed_results():
    rows = _rows()
    plan = freeze(rows, **ARMS)
    with pytest.raises(ValueError):
        report(plan, rows, {("extra", "baseline"): (False, True)})
    for bad in ((1, False), (False, "true"), (False,), [True, False], None):
        with pytest.raises(ValueError):
            report(plan, rows, {("orchard", "baseline"): bad})


def test_partial_risk_coverage_is_a_family_tie_and_missing_veto_is_never_inferred():
    rows = _rows()
    plan = freeze(rows, **ARMS)
    results = _results(rows)
    key = "orchard", "missing_explanation"
    results[key] = False, False
    audit = report(plan, rows, results)
    assert audit["by_family"]["false_pass"]["tie"] == 1
    assert audit["status"] == "NO_IMPROVEMENT"
    results[key] = False, None
    audit = report(plan, rows, results)
    assert audit["by_contrast"][key[1]]["candidate"]["vetoes"] == 0
    assert audit["by_family"]["false_pass"]["candidate"]["unknown"] == 1
    assert audit["status"] == "UNKNOWN"
