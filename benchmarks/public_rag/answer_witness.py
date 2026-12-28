"""Evidence-only reader for explicit attributes, short relations and comparisons.

A question must parse in full. Each referenced title and each relation needs
a unique local witness. Unsupported language or uncertain dates defer to the
caller. No retrieval, external knowledge or model output is consulted.
"""

import re
from datetime import date

_MONTHS = "January February March April May June July August September October November December"
_MONTH = "(?:" + "|".join(_MONTHS.split()) + ")"
_DATE = rf"(?:(?:\d{{1,2}} {_MONTH}|{_MONTH} \d{{1,2}},?) )?[1-9]\d{{2,3}}"
_RANGE = rf"(?P<birth>{_DATE})\s*[–—-]\s*(?P<death>{_DATE})(?:,? (?:in|at) [^()0-9;]{{1,65}})?"
_SINGLE = rf"(?P<label>born|died) (?P<when>{_DATE})(?:,? (?:in|at) [^()0-9;]{{1,65}})?"
_BIO = re.compile(rf"^[^()!?]{{1,140}}?\(\s*(?:{_RANGE}|{_SINGLE})\s*\)", re.I)
_ROLE = {
    "director": r"directed(?: and (?:produced|written))? by",
    "producer": r"produced by",
    "author": r"written by",
}
_COMPARISON = re.compile(
    r"which (?:film|movie|book|work) (?:has (?:the |an? )?|whose )"
    r"(director|producer|author) (?:who )?(?:is |was )?"
    r"(older|younger|(?:born|died) (?:earlier|later|first|last))"
    r"(?: than the other)?, (.+)",
    re.I,
)


class _Undetermined(Exception):
    """No unique derivation from the supplied evidence."""


def _one(items):
    if len(items) != 1:
        raise _Undetermined
    return items[0]


def _clean(text):
    return " ".join(text.replace("’", "'").replace("−", "-").split())


def _lookup(name, docs):
    return _one([p for p in docs if p["title"].casefold() == name.casefold()])


def _credit_text(work, role):
    # Do not accept a credit for a sequel, a co-credit, or a title prefix.
    text = work["text"]
    marker = _ROLE[role]
    link = _one(list(re.finditer(rf"\b{marker} ", text, re.I)))
    before = text[: link.start()]
    title = re.sub(r" \([^()]+\)$", "", work["title"])
    if not title or not before.casefold().startswith(title.casefold()):
        raise _Undetermined
    prefix = before[len(title) :]
    if not re.match(r"(?: |\(|,)", prefix) or not re.search(r"\b(?:was|is)\b", prefix, re.I):
        raise _Undetermined
    if re.search(
        r"\b(?:not|never|rumored|allegedly|sequel|prequel|remake|another|possibly)"
        r"\b|\b(?:purportedly|based on|about|inspired by|adaptation|trailer|featuring)\b"
        r"|co-$|[!?;]|\.(?! (?:It|The film) was $)",
        prefix,
        re.I,
    ):
        raise _Undetermined
    return text[link.end() :]


def _agent(work, role, docs):
    after = _credit_text(work, role)
    matches = []
    for person in docs:
        title = person["title"]
        if person is work or not after.casefold().startswith(title.casefold()):
            continue
        tail = after[len(title) :]
        if re.match(
            r"(?:$|[.](?: |$)|,? (?:and )?(?:starring|starred|written|produced|"
            r"released|featuring|with narration)\b)",
            tail,
            re.I,
        ):
            matches.append(person)
    return _one(matches)


def _namesake(query, docs):
    """Join an explicitly named dedicatee to a biography of the requested role."""
    role, source = query.groups()

    def normalized(name):
        return re.sub(r"(?<=\b[A-Z])\.", "", name).casefold()

    item = _one([doc for doc in docs if normalized(doc["title"]) == normalized(source)])
    text = item["text"]
    mention = _one(
        list(
            re.finditer(
                r"\b(?:is|was|were) named (?:[^.;]{1,95}? )?(?:after|for) ([^,.;]+)", text, re.I
            )
        )
    )
    subject = text[: mention.start()].rpartition(". ")[2].strip()
    if not (
        normalized(subject) in {normalized(source), "it", "the " + normalized(source)}
        or (
            subject.lower().startswith("the entire ")
            and subject.split()[2].lower()
            in text[: mention.start() - len(subject) - 1].lower().split()
        )
    ):
        raise _Undetermined
    name = mention[1]
    if re.search(r"\b(?:and|or|possibly|probably)\b", name, re.I):
        raise _Undetermined
    people = []
    for candidate in docs:
        title = _short_title(candidate)
        if candidate is item or not re.search(rf"(?:^| ){re.escape(title)}$", name, re.I):
            continue
        if re.search(rf"\b{re.escape(role)}\b", _definition(candidate), re.I):
            people.append(candidate)
    return [item, _one(people)]


def _subject(phrase, docs):
    namesake = re.fullmatch(
        r"(?:the )?([\w -]+?) (?:that|which|whom) (.+) (?:was|is) named (?:after|for)", phrase, re.I
    )
    if namesake:
        return _namesake(namesake, docs)
    relation = re.fullmatch(r"(?:the )?(director|author|producer) of (.+)", phrase, re.I)
    if not relation:
        return [_lookup(phrase, docs)]
    work = _work(relation[2], docs)
    return [work, _agent(work, relation[1].lower(), docs)]


def _work(name, docs):
    raw = name.casefold()
    stripped = re.sub(r"^(?:the )?(?:film|movie|book) ", "", raw)
    return _one([p for p in docs if p["title"].casefold() in {raw, stripped}])


_WHEN = rf"(?:{_DATE}|{_MONTH} \d{{4}})"
_DATE_DOUBT = re.compile(
    r"\b(?:perhaps|probably|possibly|circa|approximately|uncertain|disputed|alleged|"
    r"reportedly|alternatively|allegedly|conflicting|unconfirmed)\b"
    r"|\b(?:other|some|another|different) (?:sources?|accounts?|records?)\b"
    r"|\b\d{3,4}\s*[,;(]?\s*(?:or|rather than|instead of|not)\b[^.;]{0,48}\d"
    r"|\b\d{3,4}\s*(?:\(\s*\d{3,4}\b|/\s*\d)"
    r"|\b(?:birth|death|founding|formation|release|launch|completion) (?:date|year)\b"
    r"[^.;]{0,40}\d{3,4}\b",
    re.I,
)


def _check_dates(text):
    """Look for competing claims before parenthetical material is discarded."""
    if _DATE_DOUBT.search(text):
        raise _Undetermined


def _timeline(text, start, end):
    """A known end cannot precede a known start, at their shared precision."""

    def dates(verbs):
        return [
            _date_key(value)
            for value in re.findall(rf"\b(?:{verbs}) (?:in |on )?({_WHEN})\b", text, re.I)
        ]

    starts, ends = dates(start), dates(end)
    for precision in (1, 2, 3):
        lower = [stamp[:precision] for stamp in starts if len(stamp) >= precision]
        upper = [stamp[:precision] for stamp in ends if len(stamp) >= precision]
        if lower and upper and max(lower) > min(upper):
            raise _Undetermined


def _date_key(value):
    # Entire years have no specific month/day. Compare at shared precision.
    parts = value.replace(",", "").split()
    if len(parts) == 1:
        return (int(value),)
    if len(parts) == 2:
        try:
            return int(parts[1]), _MONTHS.split().index(parts[0].title()) + 1
        except ValueError as exc:
            raise _Undetermined from exc
    if parts[0].isdigit():
        parts[0], parts[1] = parts[1], parts[0]
    try:
        stamp = date(int(parts[2]), _MONTHS.split().index(parts[0].title()) + 1, int(parts[1]))
    except ValueError as exc:
        raise _Undetermined from exc
    return stamp.year, stamp.month, stamp.day


def _lead(person):
    """Require a subject match even when a page contains nested biographies."""
    title = re.sub(r" \([^()]+\)$", "", person["title"])
    text = person["text"]
    prefix = text.partition("(")[0]
    # A middle name in the article may be absent from its title.
    words = title.casefold().split()
    if (
        words
        and prefix.strip().casefold().startswith(words[0] + " ")
        and (len(words) == 2 and words[-1] == prefix.strip().casefold().split()[-1])
    ):
        return text
    if re.match(re.escape(title) + r"(?= |,|\()", text, re.I) or re.match(
        rf"[^()]+\([^()]+\), known as {re.escape(title)}(?:,|[.])", text, re.I
    ):
        return text
    raise _Undetermined


def _event(person, field):
    text = _lead(person)
    _check_dates(text)
    _timeline(text, "born", "died")
    found = _BIO.match(text)
    values = []
    if found:
        lead_name = text.partition("(")[0].strip()
        if lead_name.casefold() != person["title"].casefold() and not all(
            part[0].isupper() or part in {"de", "van", "von", "i", "da"}
            for part in lead_name.split()
        ):
            raise _Undetermined
        if found["label"]:
            if found["label"].lower() == {"birth": "born", "death": "died"}[field]:
                values.append(found["when"])
        else:
            birth, death = map(_date_key, (found["birth"], found["death"]))
            if birth[0] > death[0] or (len(birth) == len(death) and birth > death):
                raise _Undetermined
            values.append(found[field])
    verb = "was born" if field == "birth" else "died"
    name = re.escape(person["title"])
    for match in re.finditer(
        rf"(?:^|[.] ){name} {verb} (?:on |in )?({_DATE})(?=[.]|$| in )", text, re.I
    ):
        values.append(match[1])
    keyword = "born" if field == "birth" else "died"
    # A lifespan range already supplies both dates without a verb.
    expected = 0 if found and not found["label"] else len(values)
    # Location-only clauses carry no competing date.
    claims = re.findall(rf"\b{keyword}\b[^.;]*", text, re.I)
    dated = [claim for claim in claims if re.search(r"\d", claim)]
    if len(dated) != expected:
        raise _Undetermined
    value = _one(values)
    return value, _date_key(value)


def _place(person, field):
    """Only an explicit event-location link, retaining geographic qualifiers."""
    text = _lead(person)
    verb = "born" if field == "birth" else "died"
    if len(re.findall(rf"\b{verb}\b", text, re.I)) != 1:
        raise _Undetermined
    name = re.escape(person["title"])
    predicate = "was born" if field == "birth" else "died"
    match = re.match(
        rf"(?:{name} {predicate}|{name} ?\(\s*{verb}) "
        rf"(?:(?:on |in )?({_DATE}),? )?(?:in|at) ([^();.!?]{{1,80}})(?:[.)]|$)",
        text,
        re.I,
    )
    if not match:
        raise _Undetermined
    if match[1]:
        _date_key(match[1])
    location = match[2]
    words = location.replace(", ", " ").split()
    if re.search(r"\b(?:and|or|possibly|disputed|uncertain|reportedly)\b", location, re.I):
        raise _Undetermined
    if not words or not all(
        (word[0].isupper() and re.fullmatch(r"[^\W\d_][\w'’-]*", word))
        or (word in {"of", "de", "am", "an", "der", "the"} and 0 < i < len(words) - 1)
        for i, word in enumerate(words)
    ):
        raise _Undetermined
    return location


def _nationality(person):
    # A single, capitalized adjectival modifier of an occupation in a lead
    # definition. Reject compound identities and inferred birthplace.
    text = _lead(person)
    intro = re.sub(r"\([^()]*\)", "", text)
    if re.search(
        r"\b(?:nationality|citizen|citizenship|naturalized|dual|disputed|possibly|"
        r"allegedly|reportedly|instead|not|another)\b",
        text,
        re.I,
    ):
        raise _Undetermined
    match = re.match(
        r"[^.!?;]{1,160}?\b(?:is|was) an? ([A-Z][a-z]+(?:an|ese|ish|ic|ch)) "
        r"(?=(?:[a-z]+ ){0,2}(?:director|actor|actress|producer|writer|screenwriter|"
        r"filmmaker|physician|musician|singer|painter|author|poet|composer|tenor)\b)",
        intro,
    )
    if not match:
        raise _Undetermined
    clause = intro.partition(".")[0]
    if re.search(r"\b(?:but|although|or)\b", clause, re.I):
        raise _Undetermined
    if re.search(r"\b(?:who|whose)\b", intro[: match.start(1)], re.I):
        raise _Undetermined
    if re.search(r"\b(?:is|was) an? [A-Z]", intro[match.end() :]):
        raise _Undetermined
    return match[1]


def _same_nationality(question, docs):
    matches = re.fullmatch(r"does (.+) have the same nationality as (.+)", question, re.I)
    if matches:
        path = [_lookup(name, docs) for name in matches.groups()]
        people = path
    else:
        pair = re.fullmatch(
            r"are the directors of (?:both )?(?:films|movies) (.+?) "
            r"(?:both )?from the same country",
            question,
            re.I,
        )
        if not pair:
            raise _Undetermined
        works = [_lookup(name, docs) for name in re.split(" and ", pair[1], flags=re.I)]
        if len(works) != 2 or works[0] is works[1]:
            raise _Undetermined
        people = [_agent(work, "director", docs) for work in works]
        path = works + people
    left, right = map(_nationality, people)
    if left != right:
        raise _Undetermined  # Different adjectives need not mean different countries.
    return "yes", path


def _compare(match, docs):
    role, predicate, options = match.groups()
    predicate = predicate.lower()
    field = "death" if predicate.startswith("died") else "birth"
    works = [_lookup(part, docs) for part in re.split(" or ", options, flags=re.I)]
    if len(works) != 2 or works[0] is works[1]:
        raise _Undetermined
    people = [_agent(work, role.lower(), docs) for work in works]
    winner = _winner(people, field, predicate)
    return works[winner]["title"], [works[0], people[0], works[1], people[1]]


def _winner(people, field, predicate):
    a, b = [_event(person, field)[1] for person in people]
    if a[0] == b[0] and (a == b or min(len(a), len(b)) == 1):
        raise _Undetermined
    later = predicate.endswith(("younger", "later", "last"))
    return 0 if (a > b) == later else 1


def _short_title(doc):
    return re.sub(r" \([^()]+\)$", "", doc["title"]).strip()


def _different_medium(question, doc):
    """Only ignore a homonym if its qualifier *and* definition say otherwise."""
    medium = re.match(r"which (film|album|song|book|novel|game) ", question, re.I)
    qualifier = re.search(r" \([^()]*\b(film|album|song|book|novel|game)\)$", doc["title"], re.I)
    if not medium or not qualifier or medium[1].lower() == qualifier[1].lower():
        return False
    definition = _definition(doc)
    return qualifier[1].casefold() in definition and medium[1].casefold() not in definition


def _named_pair(question, docs):
    """Bind both option spans first; never score options by incidental mentions."""
    if not re.search(r"\b(?:or|and)\b", question, re.I):
        raise _Undetermined
    matches = []
    for left in docs:
        for right in docs:
            if left is right:
                continue
            names = []
            for doc in (left, right):
                title = _short_title(doc)
                names.append(r"(?:the )?" + re.escape(title))
            pair = re.search(
                rf"(?<![\w'-]){names[0]},? (and|or) {names[1]}(?![\w'-])", question, re.I
            )
            if pair:
                # Keep the predicate separate from titles containing words like "first".
                before = question[: pair.start()].strip(" ,").casefold()
                after = question[pair.end() :].strip(" ,").casefold()
                slots = [left, right]
                matches.append((pair.end() - pair.start(), (before, pair[1].lower(), after, slots)))
    if not matches:
        raise _Undetermined
    longest = max(n for n, _ in matches)
    options = [item for n, item in matches if n == longest]
    if len(options) > 1:
        options = [
            item for item in options if not any(_different_medium(item[0], doc) for doc in item[-1])
        ]
    return _one(options)


def _definition(doc):
    """Read the introductory noun phrase, not examples or later relationships."""
    title = _short_title(doc)
    text = re.sub(r"\([^()]*\)", "", doc["text"])
    text = _clean(text)
    lead = re.match(r"(.{1,160}?) (?:is|are|was|were) (.+)", text)
    if not lead:
        raise _Undetermined
    subject = lead[1].lower().strip(" ,")
    subject_words = re.sub(r"\b(?:jr|sr)\.", "", subject.partition(",")[0]).split()
    base = title.lower()
    # Allow an expanded personal name or a title followed by an appositive.
    if not (
        re.match(rf"(?:the )?{re.escape(base)}(?:$|,| or |:)", subject)
        or (
            len(base.split()) >= 2
            and all(word in subject_words for word in base.split())
            and not re.search(r"[;:]|\b(?:who|whose|son|daughter|wife|husband)\b", subject)
        )
    ):
        raise _Undetermined
    desc = re.split(
        r"[.;:]| (?:who|which|that|known|based|specialising|native|directed|published|"
        r"released|produced|formed|from|located|under|named|covering|played|created by|about|"
        r"concerning|inspired by|written by|on|featuring) ",
        lead[2],
        maxsplit=1,
        flags=re.I,
    )[0].strip(", ")
    if not desc or re.search(
        r"\b(?:no|not|never|unlike|neither|possibly|rather|allegedly|disputed|former)\b", desc, re.I
    ):
        raise _Undetermined
    return re.sub(r" (?:of|in|for|to)$", "", desc.casefold())


_EVENTS = (
    "formed|founded|established|created",
    "completed|finished|ended",
    "released",
    "published",
    "launched",
    "opened",
)


def _chronology(doc, event, category):
    """Extract the queried event only, excluding dates of predecessors."""
    _check_dates(doc["text"])
    text = _clean(re.sub(r"\([^()]*\)", "", doc["text"]))
    _timeline(
        text,
        "launched|opened|founded|formed|established|created",
        "completed|finished|ended|disbanded|closed|dissolved",
    )
    name = re.escape(_short_title(doc))
    if not name.strip() or not re.match(rf"(?:the )?{name}(?!\w)", text, re.I):
        raise _Undetermined
    if event == "vintage":
        # A film's year in its definition is not necessarily its release date.
        debut = re.fullmatch(r"(?:a|an) (\d{4}) [^,]*\bfilm(?: .*)?", _definition(doc))
        if not debut or re.search(r"\b(?:remake|sequel|upcoming)\b", text, re.I):
            raise _Undetermined
        release_dates = re.findall(rf"\breleased (?:on|in) ({_WHEN})\b", text, re.I)
        year = int(debut[1])
        if any(_date_key(stamp)[0] != year for stamp in release_dates):
            raise _Undetermined
        return (year,)
    if category and not re.search(rf"\b{re.escape(category)}\b", text, re.I):
        raise _Undetermined
    group = _one([verbs for verbs in _EVENTS if event in verbs.split("|")])
    pattern = rf"\b(?:{group}) (?:in|by|on) [^.;\d]{{0,60}}?({_WHEN})\b"
    # Even an unattributed competing event must not silently lose to the first.
    found = _one(list(re.finditer(pattern, text, re.I)))
    # A bare event is accepted only immediately following the entity's definition.
    first, sep, rest = text[: found.start()].partition(". ")
    prefix = rest.rpartition(". ")[2] if sep else first
    noun = category or _short_title(doc).split()[-1]
    category_pattern = rf"the {re.escape(noun)}"
    if sep:
        if not re.fullmatch(
            rf"(?:(?:it|{category_pattern}|{name}) (?:was |were )?)?", prefix, re.I
        ):
            raise _Undetermined
    elif re.search(
        r"\b(?:by|about|of|with|for|after|from|not|never|possibly)\b",
        prefix[len(_short_title(doc)) :],
        re.I,
    ) or not re.fullmatch(
        rf"(?:the )?{name} (?:was|were|is|are) "
        r"(?:(?:a|an|the) [\w -]+,? (?:that )?)?",
        prefix,
        re.I,
    ):
        raise _Undetermined
    if re.search(
        r"\b(?:not|never|reformed|possibly|circa|around|approximately|before|after)\b",
        found[0],
        re.I,
    ) or re.match(r"\s*(?:/|or |[–—-]|to )\s*\d", text[found.end() :]):
        raise _Undetermined
    return _date_key(found[1])


def _chronological_choice(predicate, pair):
    query = re.fullmatch(
        r"which (?:((?!was |is )[\w-]+) )?(?:(?:was|is) )?([a-z]+) "
        r"(first|earlier|later|last)",
        predicate,
    )
    if query:
        category, event, direction = query.groups()
    else:
        order = re.fullmatch(
            r"which (?:film|movie) (?:is |was )?(older|newer|more recent|earlier|later)", predicate
        )
        if not order:
            raise _Undetermined
        category, event, direction = "film", "vintage", order[1]
    a, b = [_chronology(doc, event, category) for doc in pair]
    precision = min(len(a), len(b))
    if a[:precision] == b[:precision]:
        raise _Undetermined
    later = direction in {"newer", "more recent", "later", "last"}
    return _short_title(pair[0 if (a > b) == later else 1])


_NUMBERS = "zero one two three four five six seven eight nine ten eleven twelve".split()


def _count_choice(predicate, pair):
    """Match the same count unit in both definitions, not any nearby number."""
    digits = r"\d{1,5}|" + "|".join(_NUMBERS)
    target = re.fullmatch(rf"which ([\w-]+) has ({digits}|more|fewer) ([\w-]+)", predicate)
    if not target:
        raise _Undetermined

    def cardinal(value):
        return int(value) if value.isdigit() else _NUMBERS.index(value)

    values = []
    for doc in pair:
        definition = _definition(doc)
        if re.search(r"\b(?:or|between|about|approximately|around|either)\b", definition):
            raise _Undetermined
        category = re.escape(target[1])
        unit = re.escape(target[3].removesuffix("s"))
        counts = re.findall(rf"\b{category} (?:in|with|of) ({digits}) {unit}s?\b", definition)
        values.append(cardinal(_one(counts)))
    if values[0] == values[1]:
        raise _Undetermined
    if target[2] in {"more", "fewer"}:
        wanted = (max if target[2] == "more" else min)(values)
    else:
        wanted = cardinal(target[2])
    if wanted not in values:
        raise _Undetermined
    return _short_title(pair[values.index(wanted)])


def _classified(predicate, definitions):
    # Compare *stated* attributes. Missing membership is never negative evidence.
    if not re.fullmatch(r"[\w-]+(?: [\w-]+){0,4}", predicate):
        raise _Undetermined
    term = predicate.removesuffix("s")
    for desc in definitions:
        if re.search(r"\b(?:by|with|for a|about|or|and not)\b", desc) or (
            re.search(r"\bof (?:a|an|the)\b", desc) and not desc.startswith("one of the ")
        ):
            raise _Undetermined
        if not re.search(rf"\b{re.escape(term)}s?(?:$|,| and | in | for | of | to )", desc):
            raise _Undetermined
    return "yes"


def _family(doc):
    desc = _definition(doc)
    if not re.search(r"\b(?:genus|species|plant|animal|family)\b", desc):
        raise _Undetermined
    facts = re.findall(
        r"\b(?:in|to|within) the family ([A-Z][a-z]+)\b", doc["text"].partition(". ")[0]
    )
    return _one(facts)


def _common_tail(values):
    """Longest common suffix of two aligned class descriptions."""
    shared = []
    for a, b in zip(*(reversed(v.split()) for v in values), strict=False):
        if a != b or a in {"the", "a", "an", "and", "of", "in"}:
            break
        shared.append(a)
    if not shared:
        raise _Undetermined
    return " ".join(reversed(shared))


def _pair_fact(question, docs):
    before, conjunction, after, pair = _named_pair(question, docs)
    if conjunction == "or" and not after:
        if re.search(r"\bhas\b", before):
            return _count_choice(before, pair), pair
        return _chronological_choice(before, pair), pair
    if conjunction != "and":
        raise _Undetermined
    if before in {"do", "does"} and after == "belong to the same family":
        a, b = map(_family, pair)
        return "yes" if a == b else "no", pair
    definitions = [_definition(doc) for doc in pair]
    if before in {"are", "were", "are both", "were both"}:
        term = after.removeprefix("both ")
        industry = re.fullmatch(r"(?:involved )?in the ([\w-]+) industry", term)
        if industry:
            sector = re.escape(industry[1])
            job = rf"\b{sector}(?:maker| (?:director|actor|producer|designer|writer|engineer))\b"
            if not all(re.search(job, d) for d in definitions):
                raise _Undetermined
            return "yes", pair
        return _classified(term, definitions), pair
    if before:
        raise _Undetermined
    after = re.sub(r"^(?:is|are|was|were|have|has) ", "", after)
    inverse = re.fullmatch(r"(?:a |an )?([\w-]+) of (?:what|which)", after)
    if inverse:
        head = re.escape(inverse[1])
        values = []
        for desc in definitions:
            terms = re.findall(rf"\b{head} of ([\w-]+)\b", desc)
            if not terms:
                terms = re.findall(rf"\b([\w-]+) {head}\b", desc)
            value = _one(terms)
            if value in {"a", "an", "the", "of", "many", "one", "two", "several"}:
                raise _Undetermined
            values.append(value)
        return _one(list(set(values))), pair
    shared = re.fullmatch(
        r"(?:which|what) (?:mutual |common )?(type|form|genre)(?: of ([\w-]+))?", after
    )
    if shared:
        values = [re.split(r" (?:in|for|of|to) ", d)[0] for d in definitions]
        suffix = _common_tail(values)
        if shared[1] == "type" and shared[2] and shared[2].removesuffix("s") != suffix.split()[-1]:
            raise _Undetermined
        if shared[1] == "genre" or (shared[1] == "type" and shared[2]):
            suffix = suffix.rpartition(" ")[0]
            if not suffix:
                raise _Undetermined
        return suffix, pair
    return _classified(after, definitions), pair


def _media_title(name, docs):
    return _one([doc for doc in docs if _short_title(doc).casefold() == name.strip('"').casefold()])


def _intro(doc):
    name = re.escape(_short_title(doc))
    claim = _one(re.findall(rf'^"?{name}"? (?:was|is) ([^.!?]+)', doc["text"], re.I))
    if re.search(r"\b(?:not|never|allegedly|possibly|disputed|rumored|unconfirmed)\b", claim, re.I):
        raise _Undetermined
    return claim


def _collection(item, medium, docs):
    """The work mentioning a collection and the collection's own entry must agree."""
    relation = rf'\bfrom (?:[\w-]+ ){{0,4}}{medium},? "([^"]+)"'
    lead = _intro(item)
    if not re.match(
        r"^(?:a|an|the) (?:[\w-]+ ){0,3}(?:single|song|track|story|chapter)\b", lead, re.I
    ) or re.search(
        r"\b(?:about|inspired by|discussing|review of|adaptation of|cover of)\b", lead, re.I
    ):
        raise _Undetermined
    title = _one(re.findall(relation, lead, re.I))
    collection = _media_title(title, docs)
    if collection is item or not re.search(rf"\b{medium}\b", _definition(collection)):
        raise _Undetermined
    return collection


def _collection_fact(question, docs):
    date_query = re.fullmatch(
        r"(when|in (?:what|which) (?:month|year)) was the (album|book|collection) "
        r"(?:containing|featuring|including) (.+) (released|published)",
        question,
        re.I,
    )
    if date_query:
        unit, medium, name, event = date_query.groups()
        item = _media_title(name, docs)
        collection = _collection(item, medium.lower(), docs)
        stamp = _one(
            re.findall(rf"\b{event} (?:on |in )?({_DATE})(?=,|[.]| |$)", _intro(collection), re.I)
        )
        if len(re.findall(rf"\b{event} (?:in |on )?{_DATE}\b", collection["text"], re.I)) != 1:
            raise _Undetermined
        _check_dates(collection["text"])
        key = _date_key(stamp)
        if unit.lower().endswith("month"):
            stamp = _one(re.findall(_MONTH, stamp, re.I))
        if unit.lower().endswith("year"):
            stamp = str(key[0])
        return stamp, [item, collection]
    lookup = re.fullmatch(
        r"(.+?) (?:is|was) (?:a|an) (?:song|track|story|chapter) from (?:what|which) "
        r"((?:[\w-]+ ){0,4}(album|book|collection) by .+)",
        question,
        re.I,
    )
    if lookup:
        item = _media_title(lookup[1], docs)
        collection = _collection(item, lookup[3].lower(), docs)
        if re.fullmatch(rf"(?:the )?{re.escape(lookup[2])}", _intro(collection), re.I):
            return _short_title(collection), [item, collection]
    raise _Undetermined


def _credited_name(question, docs):
    """Require an explicit creator credit and an explicit stage/pen name."""
    query = re.fullmatch(
        r"(?:what (?:is|was) the |what's the )?(?:real|birth|full) name of (?:the )?"
        r"([\w-]+) (?:who|that) (?:made|created|wrote|recorded) (.+)",
        question,
        re.I,
    )
    if not query:
        raise _Undetermined
    work = _media_title(query[2], docs)
    credit = re.fullmatch(
        rf"(?:a|an|the) (?:[\w-]+ ){{0,5}}(?:album|book|novel|song|poem|track|story) "
        rf"by (?:[\w-]+ ){{0,2}}{re.escape(query[1])} ([\w '-]+)",
        _intro(work),
        re.I,
    )
    if not credit:
        raise _Undetermined
    if re.search(r"\b(?:and|or|not|formerly)\b", credit[1], re.I):
        raise _Undetermined
    person = _media_title(credit[1], docs)
    alias = re.escape(_short_title(person))
    identity = re.match(
        rf"^([\w '-]+) (?:\([^()]*\),? )?(?:better )?known (?:by (?:his |her |the )?"
        rf"(?:stage|pen|professional) name |as ){alias}(?:,|[.]| )",
        person["text"],
        re.I,
    )
    if (
        not identity
        or len(identity[1].split()) < 2
        or not all(w[0].isupper() for w in identity[1].split())
    ):
        raise _Undetermined
    return identity[1], [work, person]


def _cast_fact(question, docs):
    """Bind the attribute to a named cast member, never to the film itself."""
    match = re.fullmatch(
        r"(.+?) (?:stars|starred|features|featured) (?:the )?(.+?) of (?:what|which) nationality",
        question,
        re.I,
    )
    name_query = re.fullmatch(
        r"(.+?) (?:is|was) (.+? film) (?:starring|featuring) (?:which|what) (.+)", question, re.I
    )
    if not match and not name_query:
        raise _Undetermined
    film = _media_title((match or name_query)[1], docs)
    info = _intro(film)
    details = re.fullmatch(r"(.+? film) (?:starring|featuring) (.+)", info, re.I)
    if not details or (name_query and details[1].casefold() != name_query[2].casefold()):
        raise _Undetermined
    actors = re.split(r",? and (?:directed|produced|written) by ", details[2], flags=re.I)[0]
    names = re.split(r",? and |, ", actors)
    candidates = []
    for person in docs:
        if person is film or _short_title(person) not in names:
            continue
        role = match[2] if match else name_query[3]
        lead = re.match(r"^([\w '-]+) (?:\([^()]*\) )?(?:is|was) an? ([^.]+)", person["text"])
        if not lead or not re.search(rf"\b{re.escape(role)}$", lead[2], re.I):
            continue
        if re.search(r"\b(?:not|never|rather|or|but|possibly|former|unconfirmed)\b", lead[2], re.I):
            continue
        # The credit and the biographical subject must identify the same person.
        # A shared surname (or even an initial) does not establish an alias.
        credit = _short_title(person).casefold().split()
        full = lead[1].casefold().split()
        if credit != full and not (
            len(credit) == 2
            and len(full) > 2
            and credit == [full[0], full[-1]]
            and all(part.istitle() for part in lead[1].split()[1:-1])
        ):
            raise _Undetermined
        if match:
            value = re.match(r"([A-Z][a-z]+(?:an|ese|ish|ic|ch)) ", lead[2])
            if not value:
                continue
            answer = value[1]
        else:
            answer = lead[1]
        candidates.append((answer, [film, person]))
    return _one(candidates)


def _read(question, docs):
    comparison = _COMPARISON.fullmatch(question)
    if comparison:
        return _compare(comparison, docs)
    pair = re.fullmatch(
        r"who (?:was |is )?(older|younger|(?:born|died) (?:earlier|later|first|last)), (.+)",
        question,
        re.I,
    )
    if pair:
        people = [_lookup(name, docs) for name in re.split(" or ", pair[2], flags=re.I)]
        if len(people) != 2:
            raise _Undetermined
        predicate = pair[1].lower()
        field = "death" if predicate.startswith("died") else "birth"
        return people[_winner(people, field, predicate)]["title"], people
    if question.lower().startswith(("are ", "does ")) and question.lower().endswith("country"):
        return _same_nationality(question, docs)
    if " have the same nationality as " in question.lower():
        return _same_nationality(question, docs)
    for resolver in (_pair_fact, _collection_fact, _credited_name, _cast_fact):
        try:
            return resolver(question, docs)
        except _Undetermined:
            pass
    credit = re.fullmatch(r"who (directed|produced|wrote) (.+)", question, re.I)
    if credit:
        role = {"directed": "director", "wrote": "author", "produced": "producer"}[
            credit[1].lower()
        ]
        work = _work(credit[2], docs)
        name = re.match(
            r"([A-Z][\w'-]*(?: [A-Z][\w'-]*){1,5})(?=[.](?: |$)|$| and starring )",
            _credit_text(work, role),
        )
        if not name:
            raise _Undetermined
        return name[1], [work]
    nationality = re.fullmatch(r"what nationality (?:is|was) (.+)", question, re.I)
    if nationality:
        path = _subject(nationality[1], docs)
        return _nationality(path[-1]), path
    birthday = re.fullmatch(r"what (?:is|was) the birthday of (.+)", question, re.I)
    if birthday:
        path = _subject(birthday[1], docs)
        return _event(path[-1], "birth")[0], path
    for field, predicate in (("birth", "was (.+) born"), ("death", "did (.+) die")):
        location = re.fullmatch(rf"where {predicate}", question, re.I) or re.fullmatch(
            rf"what (?:is|was) the place of {field} of (.+)", question, re.I
        )
        if location:
            path = _subject(location[1], docs)
            return _place(path[-1], field), path
        match = re.fullmatch(rf"(?:when|in (?:what|which) year) {predicate}", question, re.I)
        if not match:
            match = re.fullmatch(
                rf"what (?:is|was) the (?:date|year) of {field} of (.+)", question, re.I
            )
        if match:
            path = _subject(match[1], docs)
            value, key = _event(path[-1], field)
            year_only = re.match(r"(?:in (?:what|which)|what (?:is|was) the) year ", question, re.I)
            return str(key[0]) if year_only else value, path
    raise _Undetermined


def witness(question: str, passages: list[dict]) -> dict | None:
    """Return an answer with its minimal passage IDs, or defer on ambiguity."""
    if not isinstance(question, str) or not isinstance(passages, list):
        return None
    docs = []
    seen = set()
    for p in passages:
        if not isinstance(p, dict) or any(
            not isinstance(p.get(k), str) or not p[k].strip() for k in ("id", "title", "text")
        ):
            return None
        if p["id"] in seen:
            return None
        seen.add(p["id"])
        docs.append(dict(id=p["id"], title=_clean(p["title"]), text=_clean(p["text"])))
    try:
        answer, path = _read(_clean(question).removesuffix("?").strip(), docs)
        # An alternate source explicitly making a claim about a path entity
        # could contradict its lead. Defer rather than rank the two sources.
        for used in path:
            name = re.escape(used["title"])
            if any(
                re.search(
                    rf"(?:^|[.] ){name} (?:was |is |are |were |died |[(])", other["text"], re.I
                )
                and not _different_medium(_clean(question), other)
                for other in docs
                if other is not used
            ):
                raise _Undetermined
    except _Undetermined:
        return None
    return {"answer": answer, "citations": list(dict.fromkeys(p["id"] for p in path))}
