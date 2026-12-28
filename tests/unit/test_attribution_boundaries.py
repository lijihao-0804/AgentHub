"""Synthetic evidence boundaries for the projected arm, including its raw-answer fallback."""

import json

import pytest

from benchmarks.public_rag.answer_projection import Reading
from benchmarks.public_rag.paired_answers import Pair

ABSTAIN = {"answer": "", "unanswerable": True, "cited_chunk_ids": []}
ORDER = "Which band was formed first, East Wind or West Lane?"
EAST = ("East Wind", "East Wind is a band formed in 1980.")
WEST = ("West Lane", "West Lane is a band formed in 1995.")


def _finish(question, raw, *records):
    passages = [
        {"id": f"P{i:02d}", "title": title, "text": text} for i, (title, text) in enumerate(records)
    ]
    pair = Pair(Reading.prepare(question, passages), tuple(str(i) for i in range(len(records))))
    return json.loads(pair.finish("projected", raw, stopped=True).reply)


@pytest.mark.parametrize("raw", ["East Wind", "West Lane"])
def test_option_titles_do_not_prove_chronology(raw):
    east = ("East Wind", "No relevant information.")
    west = ("West Lane", "No relevant information.")
    assert _finish(ORDER, raw, east, west) == ABSTAIN


def test_missing_second_date_cannot_be_supplied_by_option():
    west = ("West Lane", "West Lane is a band with three members.")
    assert _finish(ORDER, "East Wind", EAST, west) == ABSTAIN


def test_two_supported_dates_still_allow_comparison():
    result = _finish(ORDER, "East Wind", WEST, EAST)
    assert result["answer"] == "East Wind"
    assert not result["unanswerable"]
    assert sorted(result["cited_chunk_ids"]) == ["P00", "P01"]


@pytest.mark.parametrize("raw", ["UNKNOWN", "Paris"])
def test_explicit_conflict_blocks_literal_fallback(raw):
    question = "Where was the director of Red Hills born?"
    work = ("Red Hills", "Red Hills was directed by Jane Doe.")
    bio = ("Jane Doe", "Jane Doe was born in Paris.")
    correction = ("Correction", "Jane Doe was not born in Paris.")
    assert _finish(question, raw, work, bio, correction) == ABSTAIN


@pytest.mark.parametrize("raw", ["UNKNOWN", "East Wind"])
@pytest.mark.parametrize("dates", ["1980 or 2001", "1980, or perhaps 2001", "1980 / 2001"])
def test_alternative_dates_straddle_other_candidate(dates, raw):
    east = ("East Wind", f"East Wind is a band formed in {dates}.")
    assert _finish(ORDER, raw, east, WEST) == ABSTAIN


def test_place_cannot_be_cut_before_the_alternative_date():
    question = "Where was the founder of North Mill born?"
    org = ("North Mill", "North Mill was founded by John Lake.")
    bio = ("John Lake", "John Lake was born in Oslo in 1940 or Stockholm in 1945.")
    assert _finish(question, "UNKNOWN", org, bio) == ABSTAIN


def test_same_surname_does_not_establish_cast_identity():
    question = "Frost Line is a drama film starring which Canadian actress?"
    film = ("Frost Line", "Frost Line is a drama film starring Ella Smith and Tim Lee.")
    bio = ("Ella Smith", "Mira Smith is a Canadian actress.")
    assert _finish(question, "UNKNOWN", film, bio) == ABSTAIN


def test_incidental_mention_does_not_expand_sufficient_citation():
    question = "What is the flag color of River City?"
    fact = ("River City", "The flag color of River City is blue.")
    mention = ("Travel Guide", "The flag of River City hangs by the window.")
    expected = {"answer": "blue", "unanswerable": False, "cited_chunk_ids": ["P00"]}
    assert _finish(question, "blue", fact) == expected
    assert _finish(question, "blue", fact, mention) == expected


def test_answer_title_and_incidental_link_cannot_replace_director_biography():
    question = "Where was the director of Red Hills born?"
    film = ("Red Hills", "Red Hills is a film directed by Jane Doe.")
    city = ("Paris", "Paris has a cinema showing Red Hills.")
    assert _finish(question, "Paris", film, city) == ABSTAIN
