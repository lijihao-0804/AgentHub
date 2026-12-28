import json

import pytest

from benchmarks.public_rag.answer_projection import Reading
from benchmarks.public_rag.answer_route import contract, finish, messages
from benchmarks.public_rag.paired_answers import Pair


def make(question, *titles):
    docs = [dict(id=f"D{i}", title=t, text=f"{t} is a trading port.") for i, t in enumerate(titles)]
    return Pair(Reading.prepare(question, docs), tuple(str(i) for i in range(len(docs))))


@pytest.mark.parametrize("q", ["Are Aster and Perle coastal?", "Which is coastal, Perle or Aster?"])
def test_two_explicit_subjects_pin_one_contract(q):
    pair = make(q, "Perle", "Aster")
    assert contract(pair.reading) == "C"
    assert messages(pair, window=4096, reserve=96) == pair.messages("C", window=4096, reserve=96)
    text = json.dumps(dict(answer="yes", unanswerable=False, cited_chunk_ids=["D1", "D0"]))
    assert finish(pair, text, stopped=True) == pair.finish("C", text, stopped=True)
    for invalid in ["yes", text.replace("D0", "D4"), ""]:
        with pytest.raises(ValueError):
            finish(pair, invalid, stopped=True)
    with pytest.raises(ValueError):
        finish(pair, text, stopped=False)


@pytest.mark.parametrize(
    ("q", "titles"),
    [
        ("Are Aster and Perle coastal?", ["Aster", "Perle Beach"]),
        ("Are Aster and Perle coastal?", ["Aster", "Perle (city)", "Perle (company)"]),
        ("Are New Perle and Perle coastal?", ["New Perle", "Perle"]),
        ("Are Aster and Lune in Perle?", ["Aster", "Perle"]),
        ("What connects Aster and Perle?", ["Aster", "Perle"]),
        ("Are Aster and Perle coastal?", ["Aster"]),
    ],
)
def test_no_structured_route_on_ambiguous_or_missing_pair(q, titles):
    pair = make(q, *titles)
    assert contract(pair.reading) == "projected"
    assert messages(pair, window=4096, reserve=96) == pair.messages(
        "projected", window=4096, reserve=96
    )
    assert finish(pair, "UNKNOWN", stopped=True) == pair.finish(
        "projected", "UNKNOWN", stopped=True
    )


def test_routes_do_not_depend_on_source_ids_or_order():
    q = "Are Aster and Perle coastal?"
    pair = make(q, "Aster", "Perle")
    another = make(q, "Perle", "Aster")
    assert contract(pair.reading) == contract(another.reading) == "C"
    assert contract(make(q, "Perle").reading) == "projected"
    assert contract(pair.reading) == "C"


def test_direct_witness_precedes_model_choice(monkeypatch):
    monkeypatch.setattr(
        "benchmarks.public_rag.answer_witness.witness",
        lambda *_: {"answer": "yes", "citations": ["D0", "D1"]},
    )
    pair = make("Are Aster and Perle coastal?", "Aster", "Perle")
    assert contract(pair.reading) == "projected"
