import json

import pytest

from benchmarks.public_rag import night_reader
from benchmarks.public_rag.paired_answers import Pair, score_observation


def docs():
    return [
        dict(
            idx=18,
            title="Red Cliff Mill",
            paragraph_text="Red Cliff Mill belongs to Oates Holding.",
        ),
        dict(idx=7, title="Oates Holding", paragraph_text="Oates Holding is registered in Neston."),
    ]


Q = "Where is the owner of Red Cliff Mill registered?"


@pytest.mark.parametrize("all_visible", [True, False])
def test_baseline_payload_is_identical_and_candidate_sees_only_same_content(all_visible):
    data = docs()
    task = Pair.select(Q, data, all_visible=all_visible)
    actual = task.messages("C", window=8192, reserve=128)
    if not all_visible:
        assert (
            actual
            == night_reader.build_request(
                dict(question=Q, paragraphs=data), "C", retrieval="linked"
            )[0]
        )
    original = json.loads(actual[-1]["content"])
    assert set(task.visible().values()) == {"18", "7"}
    short = task.messages("projected", window=8192, reserve=128)[-1]["content"]
    for p in original["passages"]:
        assert p["title"] in short and p["body"] in short
    data.clear()
    r = task.finish("projected", "Neston", stopped=True)
    assert (
        score_observation(r.reply, task.visible(), answers=["Neston"], support={"18", "7"})["joint"]
        == 1
    )


@pytest.mark.parametrize(
    "bad", [[{**docs()[0], "answer": "leak"}], docs() * 2, [], [{**docs()[0], "idx": False}]]
)
def test_rejects_ambiguous_or_unblinded_records(bad):
    with pytest.raises(ValueError):
        Pair.select(Q, bad, all_visible=True)


def test_closed_window_integrity():
    d = Pair.select(Q, docs(), all_visible=True)
    with pytest.raises(ValueError):
        d.finish("C", '{"unanswerable":true,"answer":"","cited_chunk_ids":[]}', stopped=False)
    with pytest.raises(ValueError):
        d.finish("C", '{"unanswerable":false,"answer":"a","cited_chunk_ids":["P20"]}', stopped=True)
    for arm in ("C", "projected"):
        with pytest.raises(ValueError):
            d.messages(arm, window=25, reserve=24)
    with pytest.raises(ValueError):
        d.messages("?", window=8192, reserve=128)


@pytest.mark.parametrize(
    "reply,correct,incorrect",
    [
        ("", 0, 0),
        (None, 0, 0),
        ("unknown", 0, 0),
        ('{"answer":"No","unanswerable":true,"cited_chunk_ids":[]}', 0, 0),
        ('{"answer":"No","unanswerable":false,"cited_chunk_ids":["P00"]}', 0, 1),
        ('{"answer":"","unanswerable":true,"cited_chunk_ids":[]}', 1, 0),
    ],
)
def test_missing_link_credit_requires_an_explicit_valid_refusal(reply, correct, incorrect):
    r = score_observation(reply, {"P00": "188"}, answers=[], support=set())
    assert (r["abstained"], r["answered_incomplete"]) == (correct, incorrect)
    assert r["valid"] == correct + incorrect


def test_citation_miss_does_not_erase_right_answer_or_hide_invalid_output():
    d = Pair.select(Q, docs(), all_visible=True)
    r = score_observation(
        '{"answer":"Neston","unanswerable":false,"cited_chunk_ids":["P00"]}',
        d.visible(),
        answers=["Neston"],
        support={"7", "18"},
    )
    assert (r["answer_em"], r["answer_f1"], r["joint"]) == (1, 1, 0)
    assert score_observation(None, d.visible(), answers=["Neston"], support={"7"})["valid"] == 0
    with pytest.raises(ValueError):
        score_observation(None, d.visible(), answers=[], support={"7"})
