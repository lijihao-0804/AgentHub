"""Synthetic boundaries for witness-preserving answer slices."""

import pytest

from benchmarks.public_rag.answer_span import shorten


def doc(key, title, text):
    return dict(id=key, title=title, text=text)


Q = "Do Erin and Robin have the same nationality?"
A = "Yes, both are Canadian."
PAIR = [
    doc("x", "Erin", "Erin is a Canadian poet."),
    doc("y", "Robin", "Robin is a Canadian pilot."),
]


def test_polarity_requires_two_linked_subjects():
    assert shorten(Q, PAIR[::-1], A, ["x", "y"]) == "Yes"
    assert shorten(Q, PAIR, A, ["y"]) is None
    assert shorten(Q, PAIR, A, ["x", "x"]) is None
    assert shorten(Q, PAIR, A, ["x", "z"]) is None
    assert shorten(Q, PAIR + [PAIR[0]], A, ["x", "y"]) is None
    assert shorten(Q, [PAIR[0], dict(PAIR[1], title="Erin")], A, ["x", "y"]) is None


@pytest.mark.parametrize(
    "other",
    [
        "Robin is not a Canadian pilot.",
        "Robin is a Canadian-American pilot.",
        "Robin was probably a Canadian pilot.",
        "Robin met a Canadian pilot.",
        "Robin is a writer. Erin is a Canadian pilot.",
        "Robin is an Australian pilot.",
    ],
)
def test_mere_occurrence_or_mixed_attribute_is_not_confirmation(other):
    assert shorten(Q, [PAIR[0], doc("y", "Robin", other)], A, ["x", "y"]) is None


@pytest.mark.parametrize(
    "question,answer",
    [
        (Q, ""),
        (Q, "No, both are Canadian."),
        (Q, "Yes"),
        (Q, "Maybe, both are Canadian."),
        (Q, "Yes, both are Canadian, but only by descent."),
        (Q, "Yes, both are Canadian-American."),
        ("What nationality do Erin and Robin share?", A),
        ("Do Erin and Robin have the same nationality? Explain.", A),
        ("Do Erin and Robin have different nationalities?", A),
        ("Do Erin and Lee have the same nationality?", A),
    ],
)
def test_do_not_infer_or_remove_requested_detail(question, answer):
    assert shorten(question, PAIR, answer, ["x", "y"]) is None


def test_location_requires_shared_relation():
    q = "Are East and West in the same country?"
    a = "Yes, both are in Portugal."
    docs = [
        doc("x", "East", "East is in Portugal."),
        doc("y", "West", "West is located in Portugal."),
    ]
    assert shorten(q, docs, a, ["x", "y"]) == "Yes"
    docs[1]["text"] = "West is near Portugal."
    assert shorten(q, docs, a, ["x", "y"]) is None


def test_director_requires_distinct_links_and_both_biographies():
    q = "Are the directors of both films Fire and Ice from the same country?"
    a = "Yes, both directors are Canadian."
    movies = [
        doc("a", "Fire", "Fire was directed by Erin."),
        doc("b", "Ice", "Ice was directed by Robin."),
    ]
    ids = ["y", "b", "a", "x"]
    assert shorten(q, movies + PAIR, a, ids) == "Yes"
    movies[0]["text"] = "Fire was directed by Robin."
    assert shorten(q, movies + PAIR, a, ids) is None
    movies[0]["text"] = "Fire was not directed by Erin."
    assert shorten(q, movies + PAIR, a, ids) is None


@pytest.mark.parametrize(
    "value", ["at least 20 kg", "before 1800", "North Point, Ontario", "Italian-American"]
)
def test_only_remove_verbatim_restatement(value):
    a = f"The reported value is {value}."
    p = [dict(id="p", title="Report", body=a)]
    assert shorten("What is the reported value?", p, a, ["p"]) == value
    assert shorten("What is the nominal value?", p, a, ["p"]) is None
    assert shorten("What is the reported value?", p, value, ["p"]) is None
    p[0]["body"] = "Not supported. " + value
    assert shorten("What is the reported value?", p, a, ["p"]) is None


@pytest.mark.parametrize("value", ["unknown", "uncertain", "not provided", "unavailable", "N/A"])
def test_refusal_remains_intact(value):
    a = f"The result is {value}."
    assert shorten("What is the result?", [doc("p", "Report", a)], a, ["p"]) is None


@pytest.mark.parametrize(
    "text",
    [
        "Robin (not Erin) is a Canadian pilot.",
        "Robin is a Canadian and British pilot.",
        "Robin is a Canadian or British pilot.",
    ],
)
def test_ambiguous_qualifications(text):
    assert shorten(Q, [PAIR[0], doc("y", "Robin", text)], A, ["x", "y"]) is None


def test_competing_values_and_fields():
    q = "What is the fee?"
    a = "The fee is 3 euros."
    p = doc("p", "Service", a + " The fee is 4 euros.")
    assert shorten(q, [p], a, ["p"]) is None
    assert shorten(q, [dict(p, body=a)], a, ["p"]) is None
