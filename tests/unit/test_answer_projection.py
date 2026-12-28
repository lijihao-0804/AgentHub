import json

import pytest

import benchmarks.public_rag.answer_projection as ap


def records():
    return [
        dict(id="p1", title="Plume", text="Plume was planned by Mira Allen."),
        dict(id="p2", title="Mira Allen", text="Mira Allen was trained in Evory."),
        dict(id="p3", title="Miro Allen", text="Miro Allen was trained in Stone."),
    ]


def view(q, answer, docs=None):
    docs = records() if docs is None else docs
    return json.loads(ap.project(q, docs, answer, proofs=False).reply)


QUERY = "Where was the planner of Plume trained?"


def test_exact_alias_path_and_minimality():
    assert view(QUERY, "Evory") == dict(
        answer="Evory", unanswerable=False, cited_chunk_ids=["p1", "p2"]
    )
    assert view(QUERY, "Evory", records()[:1])["unanswerable"]
    assert view(QUERY, "Stone")["unanswerable"]
    assert view(QUERY, "Plume")["unanswerable"]


def test_shared_profession_and_date_do_not_supply_links():
    p = records()
    p[0]["text"] = "Printed in an old blue journal by a hand we cannot identify."
    p[1]["text"] += " The journal was old and blue."
    assert view(QUERY, "Evory", p)["unanswerable"]
    assert view('Where was the 1976 planner of "Plume" trained?', "Evory")["unanswerable"]
    assert view('Where was the planner of "Plume" trained for "Class One"?', "Evory")[
        "unanswerable"
    ]


def test_same_title_does_not_supply_both_people_or_wrong_option():
    docs = records() + [dict(id="p4", title="Mira Allen (figure skater)", text="Skated in 1980.")]
    assert view("Did Mira Allen enter the competition?", "Yes", docs)["unanswerable"]
    assert view("Which writer planned Plume, Mira Allen or Ren Ford?", "Mira Allen")["unanswerable"]
    assert view("Is Mira Allen older than Miro Allen?", "yes")["unanswerable"]
    assert view("Did Mira Allen and Miro Allen both get trained?", "yes")["cited_chunk_ids"] == [
        "p2",
        "p3",
    ]


def test_collision_literal_and_attribution_boundaries():
    assert view(QUERY, "All")["unanswerable"]
    assert view(QUERY, "99", [{**records()[0], "text": "Plume trained planner 99.1"}])[
        "unanswerable"
    ]
    assert view(QUERY, "yes")["unanswerable"]
    assert view(QUERY, "unknown")["unanswerable"]
    assert view("Did Mira Allen and Miro Allen meet?", "Mira Allen")["unanswerable"]


@pytest.mark.parametrize(
    "bad",
    [
        [],
        [records()[0]] * 2,
        records() * 2,
        [{**records()[0], "is_supporting": True}],
        [{**records()[1], "id": ""}],
    ],
)
def test_foreign_or_ambiguous_evidence_not_accepted(bad):
    with pytest.raises(ValueError):
        ap.Reading.prepare(QUERY, bad)


def test_window_is_pinned_and_inference_cannot_change_sources():
    data = records()
    window = ap.Reading.prepare(QUERY, data)
    data[1]["text"] = "Hidden response"
    data[0]["id"] = "outside"
    msg = window.messages(window=8192, reserve=128)
    assert "Hidden response" not in str(msg)
    assert "Mira Allen" in msg[1]["content"]
    msg[1]["content"] = "Hidden response"
    assert "Hidden response" not in str(window.messages(window=8192, reserve=128))
    assert "Evory" not in repr(window)
    assert json.loads(window.finish("Evory", stopped=True).reply)["cited_chunk_ids"] == ["p1", "p2"]
    with pytest.raises(ValueError):
        window.messages(window=10, reserve=3)


@pytest.mark.parametrize(
    "answer,stopped",
    [(None, True), ("  ", True), ("{}", True), ("ok", 1), ("Evory", False), ("Evory\nStone", True)],
)
def test_blank_or_bad_completion_must_not_earn_abstention(answer, stopped):
    with pytest.raises(ValueError):
        ap.Reading.prepare(QUERY, records()).finish(answer, stopped=stopped)


def test_two_explanations_with_incompatible_values_abstain(monkeypatch):
    monkeypatch.setattr(
        "benchmarks.public_rag.answer_chain.chain", lambda *_: dict(answer="yes", citations=["p1"])
    )
    monkeypatch.setattr(
        "benchmarks.public_rag.answer_witness.witness",
        lambda *_: dict(answer="no", citations=["p2"]),
    )
    result = ap.project(QUERY, records(), "Evory")
    assert result.source == "conflict"
    assert json.loads(result.reply)["unanswerable"] is True


def test_existing_reader_reply_requires_same_proof_and_confirmed_completion():
    reading = ap.Reading.prepare(
        "Who directed Night Moss?",
        [
            dict(
                id="here",
                title="Night Moss",
                text="Night Moss was directed by Zara Brook and starring Lena Vale.",
            ),
            dict(id="else", title="Night Bloom", text="Night Bloom was directed by Lena Vale."),
        ],
    )

    def raw(alias):
        return json.dumps(dict(answer="Lena Vale", unanswerable=False, cited_chunk_ids=[alias]))

    refined = reading.refine_structured(raw("here"), stopped=True)
    assert json.loads(refined.reply) == dict(
        answer="Zara Brook", unanswerable=False, cited_chunk_ids=["here"]
    )
    assert reading.refine_structured(raw("else"), stopped=True).reply == raw("else")
    refusal = json.dumps(dict(answer="", unanswerable=True, cited_chunk_ids=[]))
    assert reading.refine_structured(refusal, stopped=True).reply == refusal
    for invalid, stopped in [
        (raw("private"), True),
        (raw("here"), False),
        ("", True),
        ("{}", True),
    ]:
        with pytest.raises(ValueError):
            reading.refine_structured(invalid, stopped=stopped)
