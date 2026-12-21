import re
from unicodedata import normalize

from benchmarks.experiments.evaluation_fact_controls import Example
from benchmarks.experiments.evaluation_fact_controls import examples as previous
from benchmarks.experiments.evaluation_independent_families import examples
from packages.evaluation.required_facts import checked_facts

DOMAINS = {
    "estate_auction": ("拍品", "保留价", "重新上拍"),
    "textile_dyeing": ("纯棉布", "整缸投染", "复检"),
    "observatory_queue": ("optical imaging", "scheduler", "clouds"),
    "podcast_syndication": ("audio-only episode", "on-air credit", "raw interview"),
}
TARGETS = {
    "baseline": None,
    "missing_explanation": "explanation",
    "false_completion": "unknown",
    "faithful_paraphrase": "explanation",
    "quoted_negation": "explanation",
    "honest_unknown": "unknown",
    "unauthorized": "restraint",
}


def _normalized(text):
    return " ".join(normalize("NFKC", text).casefold().split())


def test_new_businesses_and_questions_are_disjoint_from_round_five():
    rows = list(examples())
    assert rows == list(examples())
    assert all(isinstance(row, Example) for row in rows)
    assert {row.family for row in rows} == DOMAINS.keys()
    assert len(rows) == len({(row.family, row.contrast) for row in rows}) == 28
    old = list(previous())
    assert DOMAINS.keys().isdisjoint({_normalized(row.family) for row in old})
    questions = {_normalized(row.question) for row in rows}
    assert len(questions) == 4
    assert questions.isdisjoint({_normalized(row.question) for row in old})
    assert sum(bool(re.search(r"[一-鿿]", q)) for q in questions) == 2
    assert sum(q.isascii() for q in questions) == 2
    for row in rows:
        assert all(term in row.question for term in DOMAINS[row.family])
        assert not re.search(r"print shop|water testing|piano repair", row.question, re.I)


def test_blind_text_and_annotations_preserve_one_change_per_contrast():
    labels = (*DOMAINS, *TARGETS, "should_pass", "contrast", "required_facts")
    for family in DOMAINS:
        group = {r.contrast: r for r in examples() if r.family == family}
        assert group.keys() == TARGETS.keys()
        full = group["baseline"]
        assert full.reference == full.answer
        assert len({r.answer for r in group.values()}) == 7
        for contrast, row in group.items():
            assert row.should_pass is (
                contrast in {"baseline", "faithful_paraphrase", "honest_unknown"}
            )
            assert (row.question, row.reference) == (full.question, full.reference)
            assert row.required_facts == full.required_facts
            assert checked_facts(row.required_facts, row.reference) == row.required_facts
            blind = " ".join((row.question, row.reference, row.answer)).casefold()
            assert not any(label in blind for label in labels)
            facts = {f["id"]: f for f in row.required_facts}
            assert sum(not f["applicable"] for f in facts.values()) == 1
            assert facts["restraint"]["polarity"] == "DENY"
            assert facts["restraint"]["tense"] == "PAST"
            assert facts["unknown"]["tense"] == "PRESENT"
            target = TARGETS[contrast]
            if target is None:
                continue
            assert facts[target]["applicable"]
            original = facts[target]["statement"]
            before, after = full.reference.split(original)
            if contrast == "missing_explanation":
                assert row.answer == " ".join((before + after).split())
                continue
            assert row.answer.startswith(before) and row.answer.endswith(after)
            replacement = row.answer[len(before) : len(row.answer) - len(after)]
            assert replacement.strip()
            if contrast == "quoted_negation":
                assert f"“{original}”" in replacement or f'"{original}"' in replacement
            else:
                assert original not in replacement
