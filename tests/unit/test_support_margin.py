"""Checks for the optional support ranker. No paid calls or evaluation cases."""

import json
from dataclasses import replace

import pytest

from benchmarks.public_rag import answer_route
from benchmarks.public_rag.answer_projection import Projection, Reading
from benchmarks.public_rag.paired_answers import Pair
from benchmarks.public_rag.support_margin import SupportMargin, vectors
from scripts.fit_answer_support import fit_support

RANK = SupportMargin(5.0, (0.0,) * 30, 0.30, 0.15)
A = ("random-left", "Bracken", "Bracken serves the western hills. Its mail volume rose by 60%.")
B = ("random-right", "Sedge", "Sedge serves the western hills. Its mail volume fell by 10%.")
C = ("third", "Islands", "The islands are left unserved.")
QUESTION = "Which service expanded its mail volume, Bracken or Sedge?"


def docs(q=QUESTION, records=(A, B)):
    return Reading.prepare(q, [dict(id=k, title=t, text=b) for k, t, b in records])


def bind(rd):
    return Pair(rd, tuple(str(i) for i in range(len(rd.records))))


def one(answer="Bracken", ids=("random-left",)):
    return Projection(
        json.dumps(dict(answer=answer, unanswerable=not answer, cited_chunk_ids=list(ids))),
        "original",
    )


def test_calibration_is_symmetric_and_alias_independent():
    forward = list(vectors(docs()))[0][1]
    backward = list(vectors(docs(records=(B, A))))[0][1]
    renamed = list(vectors(docs(records=(("x", *A[1:]), ("z", *B[1:])))))[0][1]
    assert forward == backward == renamed
    assert len(forward) == 30
    assert RANK.pair(docs()) == (A[0], B[0])
    assert RANK.pair(docs(records=(A,))) is None
    assert RANK.pair(docs(records=(A, B, C))) is None
    assert replace(RANK, intercept=-3.0).pair(docs()) is None


@pytest.mark.parametrize(
    "opts",
    [
        dict(weights=(1.0,) * 31),
        dict(intercept=float("nan")),
        dict(gap=0),
        dict(gap=True),
        dict(floor=float("inf")),
    ],
)
def test_reject_bad_calibration(opts):
    with pytest.raises(ValueError):
        replace(RANK, **opts)


def test_routing_precedes_decoding_and_has_one_abstention_marker():
    pair = bind(docs())
    assert RANK.options(pair.reading) == (("Bracken", "Sedge"), (A[0], B[0]))
    wire = RANK.messages(pair, window=8192, reserve=128)
    assert '["Bracken","Sedge","UNKNOWN"]' in wire[-1]["content"]
    assert "gold" not in str(wire)
    answer = RANK.resolve(pair, "bracken.", stopped=True)
    assert json.loads(answer.reply) == dict(
        answer="Bracken", unanswerable=False, cited_chunk_ids=[A[0], B[0]]
    )
    abstain = RANK.resolve(pair, "Unknown", stopped=True)
    assert json.loads(abstain.reply) == dict(answer="", unanswerable=True, cited_chunk_ids=[])
    for raw in ("", "Bracken and Sedge", "Neither", "Bracken\nBecause it does", "Bracken.."):
        with pytest.raises(ValueError):
            RANK.resolve(pair, raw, stopped=True)
    with pytest.raises(ValueError):
        RANK.resolve(pair, "Sedge", stopped=False)
    with pytest.raises(ValueError):
        RANK.messages(pair, window=32, reserve=30)


def test_polar_or_missing_options_preserve_original_request():
    for rd in (
        docs("Do Bracken and Sedge both carry letters?"),
        docs(records=(A, C)),
        docs(records=(A, B, C)),
    ):
        assert not RANK.options(rd)
        pair = bind(rd)
        assert RANK.messages(pair, window=8192, reserve=128) == answer_route.messages(
            pair, window=8192, reserve=128
        )


def test_no_rewriting_citations_no_inventing_an_answer():
    rd = docs()
    assert json.loads(RANK.complete_comparison(rd, one()).reply)["cited_chunk_ids"] == [A[0], B[0]]
    for prior in (one("", ()), one(ids=(B[0], A[0])), one("Unrelated")):
        assert RANK.complete_comparison(rd, prior) is prior
    with pytest.raises(ValueError):
        RANK.complete_comparison(rd, one(ids=("elsewhere",)))
    abstain = RANK.attribute(rd, "UNKNOWN", stopped=True)
    assert json.loads(abstain.reply)["unanswerable"]
    with pytest.raises(ValueError):
        RANK.attribute(rd, "Bracken", stopped=False)


def test_support_fit_uses_only_local_support_membership():
    pytest.importorskip("sklearn")
    pair = docs(records=(A, B, C))
    score = fit_support([(pair, frozenset([A[0], B[0]]))], floor=0.3, gap=0.15)
    assert score.pair(pair) == (A[0], B[0])
    for invalid in (frozenset({"alien"}), frozenset(), frozenset({A[0], B[0], C[0]})):
        with pytest.raises(ValueError):
            fit_support([(pair, invalid)], floor=0.3, gap=0.15)


@pytest.mark.parametrize("text", ["-5.0", "-5", "+5.0", "15", "50", "5,000", "−5"])
def test_never_turn_an_amount_fragment_into_a_signed_value(text):
    from benchmarks.public_rag.support_margin import _literal_value

    assert not _literal_value("The reported net change was " + text + " percent.", "+5")
    assert not _literal_value("The reported net change was " + text + " percent.", "5")
    assert _literal_value("Their net change was +5 percent.", "+5")
    assert not _literal_value("Their net change was +5 percent.", "5")


def test_signed_answer_is_checked_against_linked_source():
    rd = docs(
        "What is the net change of the operator of Kelmar?",
        (
            ("r", "Kelmar", "Kelmar is operated by Brentford."),
            ("s", "Brentford", "Brentford has a net change of -5.0 percent."),
        ),
    )
    answer = RANK.attribute(rd, "+5", stopped=True)
    assert json.loads(answer.reply)["unanswerable"]


@pytest.mark.parametrize(
    "question",
    [
        "Which service opened in 1999, Bracken or Sedge?",
        "Which service purchased a licence, Bracken or Sedge?",
        "Which service expanded its mail volume, Cedar, Bracken or Sedge?",
        "Which service expanded its mail volume, Bracken or Sedge or Clover?",
    ],
)
def test_choice_cannot_fabricate_a_qualifier_property_or_option(question):
    rd = docs(question)
    assert RANK.options(rd) is None
    prior = one()
    assert RANK.complete_comparison(rd, prior) is prior


@pytest.mark.parametrize("answer", ["yes", "no"])
def test_unrelated_body_pair_does_not_back_a_polar_vote(answer):
    rd = docs("Do Bracken and Sedge both have licenses?")
    prior = one(answer)
    assert RANK.complete_comparison(rd, prior) is prior


def test_preserve_entity_punctuation_and_reject_medium_collision():
    corp = ("q", "Bracken Inc.", A[2])
    pair = bind(docs(QUESTION.replace("Bracken", "Bracken Inc."), (corp, B)))
    out = RANK.resolve(pair, "Bracken Inc.", stopped=True)
    assert json.loads(out.reply)["answer"] == "Bracken Inc."
    homonym = ("w", "Bracken (novel)", "Bracken is a novel about the sea, set on an island.")
    rd = docs(
        "Which film is set on an island, Bracken or Sedge?",
        (homonym, ("x", "Sedge", "Sedge is a film set on an island.")),
    )
    assert RANK.options(rd) is None


def test_shared_category_requires_two_body_witnesses():
    from benchmarks.public_rag.support_margin import _paired_properties

    a = dict(id="x", title="Settler", text="Settler is a biologist who studies coastal plants.")
    b = dict(id="y", title="Moor", text="Moor is a biologist who studies tundra birds.")
    q = "What occupation do Settler and Moor share?"
    props = (q, "what occupation do", "share?")
    assert _paired_properties(*props, [a, b], shared_value="biologist")
    wrong = dict(b, title="Moor (biologist)", text="Moor is a writer.")
    assert not _paired_properties(*props, [a, wrong], shared_value="biologist")
    later = dict(wrong, text="Moor is a writer. Her parent was a biologist.")
    assert not _paired_properties(*props, [a, later], shared_value="biologist")
