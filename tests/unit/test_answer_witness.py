"""Evidence-only reader tests. These are synthetic, not benchmark labels."""

import pytest

from benchmarks.public_rag.answer_witness import witness


def doc(key, title, text):
    return {"id": key, "title": title, "text": text}


@pytest.fixture
def films():
    return [
        doc("a", "Dark Sky", "Dark Sky was directed by Mel Adler and starring Alex King."),
        doc(
            "m", "Mel Adler", "Mel Ruth Adler (March 4, 1940 – May 6, 2012) was a French director."
        ),
        doc("b", "North", "North is a drama. It was directed by Ali More."),
        doc("n", "Ali More", "Ali More (5 March 1940 – 2001) was a French writer."),
    ]


@pytest.mark.parametrize(
    ("condition", "answer"),
    [
        ("who is older", "Dark Sky"),
        ("born later", "North"),
        ("who died first", "North"),
        ("died later", "Dark Sky"),
    ],
)
def test_compares_the_requested_field_independent_of_passage_order(films, condition, answer):
    question = f"Which film has the director {condition}, dark sky or North?"
    docs = [doc("z", "Mel", "Mel (1920 – 1985) was a director."), *reversed(films)]
    assert witness(question, docs) == {"answer": answer, "citations": ["a", "m", "b", "n"]}
    for i in range(len(films)):
        assert witness(question, films[:i] + films[i + 1 :]) is None


def test_minimal_proofs(films):
    assert witness("Who directed Dark Sky?", films[:1]) == {
        "answer": "Mel Adler",
        "citations": ["a"],
    }
    assert witness("When did the director of North die?", films) == {
        "answer": "2001",
        "citations": ["b", "n"],
    }
    assert witness("In what year was Mel Adler born?", films) == {
        "answer": "1940",
        "citations": ["m"],
    }
    assert witness("Who was born earlier, Ali More or Mel Adler?", films) == {
        "answer": "Mel Adler",
        "citations": ["n", "m"],
    }


@pytest.mark.parametrize(
    "text",
    [
        "North was not directed by Ali More.",
        "North was directed by Ali More and Mel Adler.",
        "North was directed by Ali More. It was directed by Mel Adler.",
        "North is the sequel to a film directed by Ali More.",
        "North starred Ali More.",
        "North was directed by Ali More Jr.",
        "Northland was directed by Ali More.",
    ],
)
def test_wrong_relation_or_ambiguous_credit(films, text):
    films[2]["text"] = text
    assert witness("When was the director of North born?", films) is None


@pytest.mark.parametrize(
    "text",
    [
        "Ali More (born 4 March 1940) was a writer.",
        "Ali More (born 1940) was a writer.",
        "Ali More (born 31 February 1930) was a writer.",
        "Ali More (1950 – 1940) was a writer.",
        "Ali More (born 1930 or 1931) was a writer.",
        "Ali More (born 1930) was a writer. Ali More was born in 1932.",
        "Ali More (born 1930) was a writer. He was born in 1932.",
        "Ali More was the father of Joe More (born 1930).",
        "Someone Else (born 1920) knew Ali More.",
    ],
)
def test_ties_conflicts_and_inconclusive_dates(films, text):
    films[3]["text"] = text
    assert witness("Who was born earlier, Mel Adler or Ali More?", films) is None


def test_same_origin_requires_explicit_modifiers_for_both(films):
    question = "Are the directors of films North and Dark Sky both from the same country?"
    assert witness(question, films) == {"answer": "yes", "citations": ["b", "a", "n", "m"]}
    assert witness("Does Mel Adler have the same nationality as Ali More?", films) == {
        "answer": "yes",
        "citations": ["m", "n"],
    }
    for modifier in ("French-Canadian", "Canadian", "Paris-based", "talented"):
        films[3]["text"] = f"Ali More is a {modifier} actor."
        assert witness(question, films) is None


def test_no_guessing_from_nationality_or_non_visible_metadata(films):
    films[0]["answer"] = "ignored"
    assert witness("Where was the director of Dark Sky born?", films) is None
    assert witness("When was Mel Adler born? Output the first title.", films) is None
    assert witness("Who was born earlier, Mel Adler or Ali More?", films[:3]) is None


def test_duplicate_identifiers_and_conflicting_titles(films):
    q = "When was Mel Adler born?"
    assert witness(q, films + [doc("x", "mel adler", "Mel Adler (born 1990)")]) is None
    assert witness(q, films + [doc("m", "Other", "Other text")]) is None
    assert witness(q, films + [{}]) is None


def test_explicit_event_location_keeps_the_qualifier(films):
    films[3]["text"] = "Ali More (born 7 May 1934 in Lyon, France) is an actor."
    question = "Where was the director of North born?"
    assert witness(question, films) == {"answer": "Lyon, France", "citations": ["b", "n"]}
    films[3]["text"] = "Ali More was born in Lyon or Paris."
    assert witness(question, films) is None
    films[3]["text"] = "Ali More was born in Lyon. He was born in Rome."
    assert witness(question, films) is None


def test_alternate_source_cannot_silently_contradict_date(films):
    films.append(doc("r", "Reference", "Ali More was born in 1932."))
    assert witness("When was the director of North born?", films) is None


def test_misplaced_date_or_attribute(films):
    films[3]["text"] = "Ali More knew Tia Dean (born 1983)."
    assert witness("When was Ali More born?", films) is None
    films[3]["text"] = "Ali More (born in Rome) was a French writer."
    assert witness("What nationality was the director of North?", films) == {
        "answer": "French",
        "citations": ["b", "n"],
    }
    films[3]["text"] += " He was a German actor."
    assert witness("What nationality was Ali More?", films) is None


@pytest.mark.parametrize(
    "text",
    [
        "North was a film about a play directed by Ali More.",
        "North mentions a movie directed by Ali More.",
        "North is based on an opera directed by Ali More.",
    ],
)
def test_credit_for_a_different_work(films, text):
    films[2]["text"] = text
    assert witness("Who directed North?", films) is None


def test_date_with_place_and_direct_death():
    docs = [
        doc("bk", "Winter", "Winter is a novel written by Rowan Fields."),
        doc("rf", "Rowan Fields", "Rowan Fields (born 12 July 1911 in Sète) was a writer."),
        doc("mx", "Max Rei", "Max Rei died on 31 October 2001."),
    ]
    assert witness("What is the date of birth of the author of Winter?", docs) == {
        "answer": "12 July 1911",
        "citations": ["bk", "rf"],
    }
    assert witness("When did Max Rei die?", docs) == {
        "answer": "31 October 2001",
        "citations": ["mx"],
    }


def test_dates_in_additional_claims_require_review(films):
    films[3]["text"] += " Another account says she was born in 1930."
    assert witness("When was Ali More born?", films) is None


def test_unrelated_location_clause_is_not_a_competing_date(films):
    films[3]["text"] += " She was born in Helsinki and died in Espoo."
    assert witness("When was Ali More born?", films) == {
        "answer": "5 March 1940",
        "citations": ["n"],
    }


def assert_pair(question, docs, answer):
    expected = {"answer": answer, "citations": [d["id"] for d in docs]}
    assert witness(question, docs) == expected
    assert witness(question, docs[::-1]) == expected
    for item in docs:
        assert witness(question, [item]) is None


@pytest.mark.parametrize(
    ("direction", "expected"),
    [
        ("first", "Delta"),
        ("later", "Echo"),
        ("last", "Echo"),
        ("earlier", "Delta"),
    ],
)
def test_event_direction_and_distracting_launch_dates(direction, expected):
    docs = [
        doc("a", "Echo", "Echo was a mission launched in 1949. The mission ended in May 1970."),
        doc("b", "Delta", "Delta is a mission launched in 1951. It was completed on 2 April 1970."),
    ]
    assert_pair(f"Which mission was completed {direction}, Echo or Delta?", docs, expected)
    assert_pair("Which mission was launched first, Echo or Delta?", docs, "Echo")


def test_formation_vs_predecessors():
    docs = [
        doc(
            "u",
            "Lake University",
            "Lake University was created in 2020 by a merger of two schools "
            "(founded in 1920 and 1930).",
        ),
        doc(
            "c", "Elm College", "Elm College is a liberal arts college. It was established in 1942."
        ),
    ]
    assert_pair("Which was founded earlier, Lake University or Elm College?", docs, "Elm College")


@pytest.mark.parametrize(
    "second",
    [
        "Red is a band. A rival band was formed in 1983.",
        "Red is a band. It was formed in 1998. It was formed in 1997.",
        "Red was not formed in 1990.",
        "Red is a band founded in 1995 or 1996.",
        "Red was formed in 1992.",
        "Red is a band formed in May 1992.",
        "Red was a band that performed in 2003.",
        "Red is an album by a band formed in 1993.",
    ],
)
def test_do_not_compare_ambiguous_or_unrelated_years(second):
    docs = [doc("a", "Blue", "Blue is a band formed in 1992."), doc("b", "Red", second)]
    assert witness("Which was formed first, Red or Blue?", docs) is None


def test_medium_must_be_proven():
    docs = [doc("a", "West", "West is a 1990 film."), doc("b", "East", "East is a 1985 film.")]
    q = "Which film is more recent, West or East?"
    assert_pair(q, docs, "West")
    album = doc("c", "East (album)", "East is a 2005 studio album.")
    assert witness(q, docs + [album]) == witness(q, docs)
    assert witness(q, [docs[0], album]) is None
    assert witness(q, docs + [doc("d", "East (film)", "East is a 2007 film.")]) is None
    assert witness("Which film was released later, West or East?", docs) is None


def test_taxonomy_is_not_implied_by_similar_names():
    docs = [
        doc("x", "Redleaf", "Redleaf is a genus of plants in the family Abaceae."),
        doc("y", "Redtree", "Redtree is a genus of plants belonging to the family Baaceae."),
    ]
    q = "Do Redleaf and Redtree belong to the same family?"
    assert_pair(q, docs, "no")
    docs[1]["text"] = "Redtree is a species in the family Abaceae."
    assert_pair(q, docs, "yes")
    docs[1]["text"] = "Redtree is a species. Its host is in the family Abaceae."
    assert witness(q, docs) is None


def test_shared_role_requires_two_definitions():
    docs = [
        doc("a", "Alex Li", "Alex Jae Li is a writer and pianist."),
        doc("b", "Nia Reed", "Nia Reed is a pianist, actor and poet."),
    ]
    q = "Are Alex Li and Nia Reed both pianists?"
    assert_pair(q, docs, "yes")
    for text in [
        "Nia Reed is a writer about pianists.",
        "Nia Reed is not a pianist.",
        "Nia Reed is the daughter of a pianist.",
        "Nia Reed is a pianist's friend.",
    ]:
        docs[1]["text"] = text
        assert witness(q, docs) is None


def test_common_description_needs_a_shared_head():
    docs = [
        doc("a", "Skyline", "Skyline is a coastal public airport."),
        doc("b", "Canal", "Canal is a joint public airport."),
    ]
    q = "Skyline and Canal, are which type of airports?"
    assert_pair(q, docs, "public")
    docs[0]["text"] = "Skyline is a coastal public company."
    assert witness(q, docs) is None


def test_count_requires_same_unit_and_unique_winner():
    docs = [
        doc("a", "Brook", "Brook is a novel in two parts."),
        doc("b", "Sea", "Sea is a novel in 4 parts."),
    ]
    q = "Which novel has four parts, Brook or Sea?"
    assert_pair(q, docs, "Sea")
    for text in [
        "Brook is a novel in 4 parts.",
        "Brook is a novel in three chapters.",
        "Brook is a novel in two parts or four parts.",
    ]:
        docs[0]["text"] = text
        assert witness(q, docs) is None


def test_release_of_collection_not_single():
    docs = [
        doc("a", "Blues (song)", 'Blues is a single released in 2001 from the album "Storm".'),
        doc("b", "Storm (album)", "Storm is an album released on 21 August 2003."),
    ]
    assert_pair("In which year was the album featuring Blues released?", docs, "2003")
    assert_pair("In what month was the album containing Blues released?", docs, "August")
    docs[0]["text"] = 'Blues is a song about the album "Storm".'
    assert witness("When was the album containing Blues released?", docs) is None


def test_cast_members_must_match_both_credit_and_description():
    docs = [
        doc("a", "Winter", "Winter is a comedy film starring Arya Moss and May Reed."),
        doc("b", "Arya Moss", "Arya Moss is a French stage actress."),
    ]
    q = "Winter starred the stage actress of what nationality?"
    assert_pair(q, docs, "French")
    assert (
        witness(q, docs + [doc("c", "May Reed", "May Reed is an Italian stage actress.")]) is None
    )
    docs[0]["text"] = "Winter is a comedy film directed by Arya Moss and starring May Reed."
    assert witness(q, docs) is None


def test_stage_name_needs_the_link():
    docs = [
        doc("a", "Night (book)", "Night is a book by novelist Ash."),
        doc("b", "Ash", "Kim Lake (born 1990), better known by her pen name Ash, is a novelist."),
    ]
    q = "What is the real name of the novelist who wrote Night?"
    assert_pair(q, docs, "Kim Lake")
    docs[1]["text"] = "Kim Lake (born 1990) is a novelist who wrote about Ash."
    assert witness(q, docs) is None


def test_namesake_must_be_explicit_with_the_correct_role():
    docs = [
        doc("s", "Lake Library", "Lake Library was named after the poet Nia Lake."),
        doc("p", "Nia Lake", "Nia May Lake (born 4 June 1958) is an Irish poet."),
    ]
    q = "What is the birthday of the poet that Lake Library is named after?"
    assert_pair(q, docs, "4 June 1958")
    assert witness(q.replace("poet", "scientist"), docs) is None
    docs[0]["text"] = "Lake Library is in town. The nearby hall was named after Nia Lake."
    assert witness(q, docs) is None


def test_same_title_does_not_supply_wrong_work():
    docs = [
        doc("s", "Wind (track)", 'Wind is a song from the album "Sky".'),
        doc("b", "Sky (book)", "Sky is a book released on June 1, 1935."),
    ]
    assert witness("When was the album containing Wind released?", docs) is None


def test_duplicate_credit_and_negation():
    docs = [
        doc("w", "Ash", "Ash is a drama film starring Leah East and Brie South."),
        doc("p", "Leah East", "Leah East is an actor but not a singer."),
    ]
    q = "Ash is a drama film starring which singer?"
    assert witness(q, docs) is None


@pytest.mark.parametrize(("word", "expected"), [("more", "Dawn"), ("fewer", "Dusk")])
def test_counts_follow_the_direction_even_when_order_reverses(word, expected):
    docs = [
        doc("a", "Dawn", "Dawn is an opera in three acts."),
        doc("b", "Dusk", "Dusk is an opera in 2 acts."),
    ]
    assert_pair(f"Which opera has {word} acts, Dawn or Dusk?", docs, expected)
    assert_pair(f"Which opera has {word} acts, Dusk or Dawn?", docs[::-1], expected)


def test_collection_is_not_proved_by_a_review_or_conflicting_release_dates():
    docs = [
        doc("a", "Mist", 'Mist is a review of a song from the album "Fog".'),
        doc("b", "Fog", "Fog is an album released in 1990."),
    ]
    q = "When was the album featuring Mist released?"
    assert witness(q, docs) is None
    docs[0]["text"] = 'Mist is a song from the album "Fog".'
    docs[1]["text"] += " It was released in 1992."
    assert witness(q, docs) is None


def test_creator_credit_does_not_follow_from_illustration():
    docs = [
        doc("a", "Brook", "Brook is a book illustrated by writer Pine."),
        doc("b", "Pine", "Devin Reed (born 1985), known by the pen name Pine, is a writer."),
    ]
    assert witness("What is the full name of the writer who wrote Brook?", docs) is None


def test_multiple_competing_credits_are_unresolved():
    docs = [
        doc("w", "Hill", "Hill is a 1990 film starring Lou Far and Dee Moss."),
        doc("a", "Lou Far", "Lou Far is an American actor."),
        doc("b", "Dee Moss", "Dee Moss is an American actor."),
    ]
    q = "Hill is a 1990 film starring which American actor?"
    assert witness(q, docs) is None
    assert_pair(q, docs[:2], "Lou Far")


@pytest.mark.parametrize(
    "text",
    [
        "Oak is a band formed in 1980, or perhaps 2001.",
        "Oak is a band formed in 1980 (or 2001).",
        "Oak is a band formed in 1980/81.",
        "Oak is a band formed in 1980 / 2001.",
        "Oak is a band formed in 1980 – 2001.",
        "Oak is a band formed in 1980. Its official founding year is 2001.",
        "Oak is a band formed in 1980–2001.",
        "Oak is a band formed in the 1980s.",
        "Oak is a band formed in 1980. Other sources date its founding to 2001.",
        "Oak is a band formed in 1980. It was actually established in 2001.",
        "Oak is a band formed in 1980. Its founding date is disputed.",
        "Oak is a band formed in 1980. It disbanded in 1979.",
    ],
)
def test_no_ordering_uncertain_or_inconsistent_events(text):
    docs = [doc("a", "Oak", text), doc("b", "Elm", "Elm is a band formed in 1995.")]
    for direction in ("first", "last"):
        assert witness(f"Which band was formed {direction}, Oak or Elm?", docs) is None


@pytest.mark.parametrize(
    "bio",
    [
        "Mira Nash (born 1962) is a Canadian actress.",
        "Erin Nash (born 1962) is a Canadian actress.",
        "Ella Nash Brown (born 1962) is a Canadian actress.",
        "Ella and Mira Nash (born 1962) are Canadian actresses.",
    ],
)
def test_cast_requires_identity_not_just_surname(bio):
    docs = [
        doc("a", "Lunar", "Lunar is a drama film starring Ella Nash."),
        doc("b", "Ella Nash", bio),
    ]
    assert witness("Lunar starred the actress of what nationality?", docs) is None
    assert witness("Lunar is a drama film starring which Canadian actress?", docs) is None


def test_cast_middle_names_are_compatible():
    docs = [
        doc("a", "Lunar", "Lunar is a drama film starring Ella Nash."),
        doc("b", "Ella Nash", "Ella Mae Nash (born 1962) is a Canadian actress."),
    ]
    assert_pair("Lunar starred the actress of what nationality?", docs, "Canadian")
    assert_pair("Lunar is a drama film starring which Canadian actress?", docs, "Ella Mae Nash")


@pytest.mark.parametrize(
    "biography",
    [
        "Tor Rose was born in 2002. Tor Rose died in 1997.",
        "Tor Rose (born 2002) was an actor. He died in 1997.",
        "Tor Rose (born 2002) was an actor. Some sources give 1997 as his birth year.",
    ],
)
def test_conflicting_biographical_claims(biography):
    assert witness("When was Tor Rose born?", [doc("a", "Tor Rose", biography)]) is None


def test_completion_must_not_precede_start():
    docs = [
        doc("a", "Raven", "Raven was a mission launched in 2010. It ended in 1995."),
        doc("b", "Rook", "Rook was a mission launched in 1997. It ended in 1999."),
    ]
    assert witness("Which mission was completed first, Raven or Rook?", docs) is None
    assert witness("Which mission was launched first, Raven or Rook?", docs) is None


def test_disputed_collection_release():
    docs = [
        doc("a", "Lily", 'Lily is a song from the album "Bay".'),
        doc("b", "Bay", "Bay is an album released in 1990, or possibly 2001."),
    ]
    assert witness("In which year was the album containing Lily released?", docs) is None


def test_conflicting_film_vintage_and_release():
    docs = [
        doc("x", "Two Moons", "Two Moons is a 1980 film. It was released in 2001."),
        doc("y", "One Sun", "One Sun is a 1995 film."),
    ]
    assert witness("Which film is more recent, Two Moons or One Sun?", docs) is None


def test_clear_start_and_end_each_keep_their_own_direction():
    docs = [
        doc("x", "Stratus", "Stratus is a mission launched in 1980. It ended in 2001."),
        doc("y", "Cloud", "Cloud is a mission launched in 1995. It ended in 1997."),
    ]
    assert_pair("Which mission was launched first, Stratus or Cloud?", docs, "Stratus")
    assert_pair("Which mission was completed first, Stratus or Cloud?", docs, "Cloud")
