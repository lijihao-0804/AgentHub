"""Offline contrasts for the opt-in reader. No answer labels enter the verifier."""

import json

import pytest

from benchmarks.public_rag import evidence_reader as er
from benchmarks.public_rag import night_reader as nr


def messages(question, *pairs):
    passages = [
        {"id": f"P{i:02}", "title": title, "body": body} for i, (title, body) in enumerate(pairs)
    ]
    return [
        {"role": "system", "content": nr.POLICIES["B"]},
        {"role": "user", "content": json.dumps({"question": question, "passages": passages})},
    ]


def answer(value, *indices):
    return json.dumps(
        {"answer": value, "unanswerable": False, "cited_chunk_ids": [f"P{i:02}" for i in indices]}
    )


@pytest.mark.parametrize(
    ("question", "first", "last", "intermediate", "value"),
    [
        (
            "Which city manages the library of Acacia?",
            ("Orchid", "The library of Acacia is Orchid."),
            ("Lima", "The city of Lima manages Orchid."),
            "Orchid",
            "Lima",
        ),
        (
            "哪家公司负责星云的仓库？",
            ("北门", "星云的仓库叫北门。"),
            ("长风", "北门由长风公司负责。"),
            "北门",
            "长风",
        ),
    ],
)
def test_terminal_role_needs_its_own_fact(question, first, last, intermediate, value):
    partial = messages(question, first)
    raw = answer(intermediate, 0)
    assert er.review(partial, raw) == er.Decision(er.ABSTAIN, "role")
    assert er.review(partial, raw, checks=er.CHECKS - {"role"}).reply == raw
    complete = messages(question, first, last)
    assert er.gate_reply(complete, answer(value, 1, 0)) == answer(value, 1, 0)


@pytest.mark.parametrize(
    ("question", "first", "second", "correct"),
    [
        (
            "Where is the device used by Alder?",
            ("Alder", "Alder uses NX-35."),
            ("NX-36", "NX-36 is in Madrid."),
            ("NX-35", "NX-35 is in Madrid."),
        ),
        (
            "高原团队的设备在哪里？",
            ("高原", "高原团队使用ＮＸ－３５。"),
            ("设备", "NX-36在Madrid。"),
            ("设备", "NX-35在Madrid。"),
        ),
    ],
)
def test_identity_not_shared_prefix(question, first, second, correct):
    raw = answer("Madrid", 0, 1)
    bad = messages(question, first, second)
    assert er.review(bad, raw) == er.Decision(er.ABSTAIN, "link")
    assert er.review(bad, raw, checks=er.CHECKS - {"link"}).reply == raw
    assert er.gate_reply(messages(question, first, correct), raw) == raw


def test_competing_named_records_need_a_handoff():
    question = "Where is the printer of the museum in Turin?"
    left = ("Azalea", "The museum in Turin is Azalea.")
    alt = ("Milan", "The museum in Milan is Marigold.")
    middle = ("Marigold", "Marigold uses the printer Figaro.")
    end = ("Figaro", "Figaro is located in Paris.")
    raw = answer("Paris", 0, 2, 3)
    assert er.review(messages(question, left, alt, middle, end), raw).reason == "link"
    right = ("Azalea", "Azalea uses the printer Figaro.")
    assert er.gate_reply(messages(question, left, alt, right, end), raw) == raw


@pytest.mark.parametrize(
    ("q", "source", "first", "end", "last"),
    [
        (
            "What is the director of the school that Vera attended?",
            "Vera attended the school named Aurora.",
            "Aurora",
            "Aurora's director is Lucia.",
            "Lucia",
        ),
        (
            "青云的合作社的负责人是谁？",
            "青云的合作社是北斗。",
            "北斗",
            "北斗的负责人是张明。",
            "张明",
        ),
    ],
)
def test_nested_intermediate_is_not_the_requested_attribute(q, source, first, end, last):
    msg = messages(q, (first, source))
    assert er.review(msg, answer(first, 0)).reason == "role"
    msg = messages(q, (first, source), (last, end))
    assert er.review(msg, answer(last, 0, 1)).reason == "kept"


def test_inferred_value_is_not_a_join_across_citation_boundaries():
    msg = messages("Value?", ("Report", "North"), ("City", "Harbour"))
    assert er.review(msg, answer("North Harbour", 0, 1), checks={"span"}).reason == "span"
    assert er.review(msg, answer("North Harbour", 0, 1)).reason == "kept"


@pytest.mark.parametrize(
    ("q", "negative", "name", "body", "value"),
    [
        (
            "Where is Juniper?",
            "Where is Juniper not located?",
            "Juniper",
            "Juniper is not located in Rome.",
            "Rome",
        ),
        ("山泉位于哪里？", "山泉不在哪？", "山泉", "山泉并不在城北。", "城北"),
    ],
)
def test_negative_location_is_not_positive_support(q, negative, name, body, value):
    raw = answer(value, 0)
    assert er.review(messages(q, (name, body)), raw).reason == "negation"
    assert er.review(messages(negative, (name, body)), raw).reason == "kept"


def test_intermediate_mention_alone_is_not_assignment():
    msg = messages(
        "What is the supervisor of the firm that acquired Rowan?",
        ("Orchid", "Orchid acquired Rowan. The firm is run by Mia."),
    )
    assert er.review(msg, answer("Mia", 0)).reason == "kept"


@pytest.mark.parametrize(
    ("value", "text"),
    [("17", "117"), ("12", "12.5"), ("4", "-4"), ("XX-12", "XX-123"), ("BB-1", "BB-1-A")],
)
def test_binding_is_not_a_substring(value, text):
    raw = answer(value, 0)
    msg = messages("读取该值", ("读数", text))
    assert er.review(msg, raw, checks=er.BALANCED).reason == "literal"
    assert er.gate_reply(messages("读取该值", ("读数", f"值是{value}。")), raw) == raw


def test_answer_only_in_uncited_source():
    msg = messages("Name the capital.", ("Report", "None given."), ("Map", "Lima"))
    raw = answer("Lima", 0)
    assert er.review(msg, raw).reason == "binding"
    assert er.review(msg, raw, checks=er.BALANCED).reason == "kept"
    assert er.review(msg, raw, checks=er.CHECKS - {"binding"}).reply == raw
    assert er.gate_reply(msg, answer("Lima", 1)) == answer("Lima", 1)


def test_span_ablation_has_a_paraphrase_cost():
    msg = messages("How long?", ("Duration", "Two hours."))
    raw = answer("2 hours", 0)
    assert er.gate_reply(msg, raw) == raw
    assert er.review(msg, raw, checks={"span"}).reason == "span"


def test_separate_comparison_and_decades():
    msg = messages(
        "Which was built earlier, AX-1 or AX-2?",
        ("AX-1", "Built in the 1980s."),
        ("AX-2", "Built in the 1990s."),
    )
    assert er.gate_reply(msg, answer("AX-1", 0, 1)) == answer("AX-1", 0, 1)
    assert er.review(msg, answer("AX-1", 0)).reason == "link"


def test_start_binding_is_opt_in_and_rejects_ambiguous_titles():
    q = "Who painted Dawn?"
    start = ("Dawn (painting)", "The artist of Dawn is Keiko.")
    end = ("Keiko", "Keiko is the artist.")
    msg = messages(q, end, start)
    raw = answer("Keiko", 0)
    assert er.gate_reply(msg, raw) == raw
    result = er.review(msg, raw, bind_start=True)
    assert result.reason == "bound"
    assert json.loads(result.reply) == json.loads(answer("Keiko", 1, 0))
    ambiguous = messages(q, end, start, ("Dawn", "An unrelated film."))
    assert er.review(ambiguous, raw, bind_start=True).reply == raw


@pytest.mark.parametrize(
    "raw",
    [
        "",
        "not JSON",
        answer("Ada", 1),
        answer("Ada", 0, 0),
        '{"answer":"","unanswerable":true,"cited_chunk_ids":["P00"]}',
        '{"answer":"Ada","answer":"","unanswerable":true,"cited_chunk_ids":[]}',
    ],
)
def test_invalid_replies_do_not_become_correct_abstentions(raw):
    msg = messages("Who?", ("Name", "Ada"))
    assert er.review(msg, raw) == er.Decision(raw, "invalid")
    assert er.review(msg, er.ABSTAIN) == er.Decision(er.ABSTAIN, "abstained")


def test_duplicate_alias_is_not_a_reader_abstention():
    msg = messages("Who?", ("Person", "Ada"), ("Person", "Ben"))
    msg[1]["content"] = msg[1]["content"].replace("P01", "P00")
    with pytest.raises(ValueError, match="ambiguous"):
        er.review(msg, answer("Ben", 0))


def test_same_render_and_old_scoring_contract():
    row = {
        "question": "Which city manages the library of Acacia?",
        "paragraphs": [
            {"idx": 8, "title": "Acacia", "paragraph_text": "The library is Orchid."},
            {"idx": 5, "title": "Orchid", "paragraph_text": "The city of Lima manages Orchid."},
        ],
    }
    old, visible = nr.build_request(row, retrieval="protected")
    assert er.build_request(row, retrieval="protected") == (old, visible)
    msg, ids = er.build_request(row, "E", retrieval="protected")
    assert ids == visible and msg[1] == old[1] and msg[0] != old[0]
    assert er.with_policy(old) == msg
    for rerank in (False, True):
        ref, refs = er.reference_request(
            dict(row, gold="not part of the projection"), rerank=rerank
        )
        assert refs == visible and ref[1] == old[1]
        assert ref[0] == {"role": "system", "content": er.REFERENCE_POLICY}
        assert er.ABSTAIN in ref[0]["content"] and ref[0] != old[0]
    with pytest.raises(ValueError):
        er.reference_request(row, rerank=1)
    for p in row["paragraphs"]:
        p["is_supporting"] = True
    row["answer"] = "Lima"
    assert er.build_request(row, "E", retrieval="protected") == (msg, ids)
    assert nr.score_response(row, ids, er.gate_reply(msg, answer("Lima", 0, 1)))["joint"] == 1
