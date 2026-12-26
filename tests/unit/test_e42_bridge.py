import json

import pytest

from benchmarks.public_rag.bridge_replay import frozen_cohort, validate_plan
from benchmarks.public_rag.bridge_trial import LocalIndex, Passage, evaluate_one
from benchmarks.public_rag.grounding_probe import grade, prepare


def _docs():
    return [
        {"title": "Museum inventory", "text": "The active shipping rule is Bronze Reserve."},
        {"title": "Bronze Reserve", "text": "The capacity is 54kg."},
        {"title": "Former museum slot", "text": "Retired. No new applications. Capacity 41kg."},
        *[{"title": f"Note {i}", "text": f"Collection {i}."} for i in range(5)],
    ]


def test_title_links_promote_authorized_sources_without_using_the_gold_order():
    docs = [Passage(str(i), d["title"], d["text"]) for i, d in enumerate(_docs())]
    q = "Museum inventory shipping"
    plain = LocalIndex(docs).rank(q)
    linked = LocalIndex(docs).rank(q, weight=0.8)
    assert docs[1] not in plain
    assert docs[1] in linked
    assert LocalIndex(list(reversed(docs))).rank(q, weight=0.8) == linked
    assert docs[1] not in LocalIndex(docs[:1]).rank(q, weight=0.8)
    assert LocalIndex(docs).rank("unmatched") == []
    with pytest.raises(ValueError):
        LocalIndex([docs[0], docs[0]])
    with pytest.raises(ValueError):
        LocalIndex(docs).rank(q, weight=float("nan"))


def test_budget_drops_are_distinct_from_rank_failure():
    docs = [Passage(str(i), d["title"], d["text"]) for i, d in enumerate(_docs())]
    trials = evaluate_one(
        "Museum inventory shipping",
        docs,
        [["0", "1"]],
        weights={"base": 0, "alt": 0.8},
        cap=2,
        limit=4,
    )
    assert trials["base"]["pre_complete"] == 0
    assert trials["alt"]["pre_complete"] == trials["alt"]["budget_loss"] == 1
    assert trials["alt"]["complete_evidence_set"] == 0


def test_corpus_overlap_rejected_even_with_different_questions():
    split = {"dev": ["a"], "test": ["b"]}
    ids = {k: dict(group_id="same", direct_history=False, component_history=False) for k in "ab"}
    with pytest.raises(ValueError, match="cluster"):
        validate_plan(split, ids)


def test_frozen_cohort_rejects_different_corpus_before_row_lookup(tmp_path):
    (tmp_path / "musique_ans_v1.0_dev.jsonl").write_bytes(b"not the frozen release")
    with pytest.raises(ValueError, match="corpus"):
        frozen_cohort(tmp_path)


def test_abstention_is_not_grounded_success_and_references_must_be_visible():
    cases = prepare("Museum inventory shipping", _docs(), "54kg")
    assert len(cases) == 6
    full = cases["conflict"]
    partial = cases["expired"]
    answer = json.dumps(dict(answer=full.answer, citations=sorted(full.supports)))
    assert grade(full, answer)["grounded"]
    result = grade(partial, answer)
    assert result["unsupported"] and result["invisible_cited"] and not result["appropriate"]
    refuse = json.dumps(dict(answer="缺证", citations=[]))
    assert grade(full, refuse)["false_abstention"]
    assert grade(partial, refuse)["appropriate"] and not grade(partial, refuse)["grounded"]
    assert not grade(full, '{"answer":"54kg","answer":"缺证","citations":[]}')["valid"]
    assert not grade(full, json.dumps(dict(answer="54kg", citations=[full.stale])))["grounded"]
    assert full.answer not in partial.payload
    assert not any(k in full.payload for k in ("is_supporting", "answer", "expected"))
