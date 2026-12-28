"""Conservative, extractive multi-hop reader over the caller's visible passages.

Parse the question into a path from a named subject. Each edge needs its own
subject-bound assertion. In particular, a mention, a matching surname, or the
existence of a plausible destination article is never itself an edge.
"""

from __future__ import annotations

import re
import unicodedata

_ROLES = {
    "director": "directed",
    "producer": "produced",
    "author": "written",
    "founder": "founded|established",
    "publisher": "published",
    "owner": "owned",
    "operator": "operated",
    "developer": "developed",
    "designer": "designed",
    "composer": "composed",
    "editor": "edited",
    "creator": "created",
    "inventor": "invented",
    "acquirer": "acquired",
    "manufacturer": "manufactured",
}
_FIELDS = {
    "birthplace": "place of birth|birthplace|birth place",
    "deathplace": "place of death|deathplace|death place",
    "burial": "place of burial|burial place",
    "birth": "date of birth|birth date|birthday|birthdate",
    "death": "date of death|death date",
    "founded": "founding date|date of establishment|foundation date|founded|established",
    "headquarters": "headquarters|head office|headquarter location",
    "location": "location|city",
    "education": "alma mater",
    "employer": "employer|workplace",
    "nationality": "nationality",
    "country": "country|country of origin",
    "capital": "capital|capital city",
    "ceo": "ceo|chief executive officer",
    "spouse": "spouse",
    "father": "father",
    "mother": "mother",
    "wife": "wife",
    "husband": "husband",
    **{role: role for role in _ROLES},
}
_LABELS = {label: key for key, labels in _FIELDS.items() for label in labels.split("|")}
_LABELS["writer"] = "author"
_GRAND = {
    f"{side} grand{parent}": (first, parent)
    for side, first in (("maternal", "mother"), ("paternal", "father"))
    for parent in ("father", "mother")
}
_NOUN = "|".join(sorted(_LABELS.keys() | _GRAND.keys(), key=len, reverse=True))
_TYPE = r"(?:the )?(?:film|movie|novel|book|magazine|company|university|city|song) "
_VERBS = {
    "born": ("birthplace", "birth"),
    "die|died": ("deathplace", "death"),
    "buried": ("burial", None),
    "founded|established": ("location", "founded"),
    "headquartered|based": ("headquarters", None),
    "located": ("location", None),
    "work(?:s|ed)?(?: at| for)?": ("employer", None),
    "study|graduate from": ("education", None),
    "from": ("country", None),
}
_RELATIVES = {
    "directed": "director",
    "wrote": "author",
    "founded|established": "founder",
    "published": "publisher",
    "created": "creator",
    "produced": "producer",
    "employs": "employer",
    "owns": "owner",
    "runs": "operator",
    "acquired": "acquirer",
    "designed": "designer",
    "invented": "inventor",
    "manufactured": "manufacturer",
    "developed": "developer",
    "edited": "editor",
    "composed": "composer",
}


def _clean(text: str) -> str:
    return " ".join(unicodedata.normalize("NFC", text).replace("’", "'").split())


def _path(question: str, titles: set[str]) -> tuple[str, list[str]] | None:
    """Peel outer operators, leaving a literal subject for the first lookup."""
    q = question.casefold().rstrip("? ")
    if re.search(r"\b(?:both|either|compare|earlier|later|older|younger|versus)\b", q):
        return None
    match = re.fullmatch(
        r"(where|when|(?:in )?(?:what|which) year|(?:in )?(?:what|which) (?:city|country)) "
        r"(?:(?:is|are|did|do|does|was|were) )?(.+)",
        q,
    )
    reverse = []
    if match:
        wh, q = match.groups()
        q = q.removesuffix(" in")
        for verb, (place, date) in _VERBS.items():
            if m := re.fullmatch(rf"(.+?) (?:is |was )?(?:{verb})", q):
                key = date if wh == "when" or wh.endswith("year") else place
                if not key or (wh.endswith("country") and key != "country"):
                    return None
                reverse.append(key + ("_year" if wh.endswith("year") else ""))
                q = m[1]
                break
        else:
            if wh not in ("where", "when"):
                return None
    else:
        if not q.startswith(("who ", "what ", "which ")):
            return None
        q = re.sub(r"^(?:who|what|which) (?:(?:is|was|are|were) )?", "", q, count=1)
        q = re.sub(r"^(?:company|organization|person|artist|team) ", "", q)
        if m := re.fullmatch(r"(?:school|university|college) did (.+) attend", q):
            q = m[1]
            reverse.append("education")
        if m := re.fullmatch(r"nationality (?:is|was) (.+)", q):
            q = m[1]
            reverse.append("nationality")
        for verb, role in _RELATIVES.items():
            if m := re.fullmatch(rf"(?:{verb}) (.+)", q):
                q = m[1]
                reverse.append(role)
                break
    while len(reverse) <= 5:
        if q in titles:
            break
        if m := re.fullmatch(rf"(?:the )?({_NOUN}) (?:of|for) (.+)", q):
            noun, q = m.groups()
        elif m := re.fullmatch(rf"(.+)'s ({_NOUN})", q):
            q, noun = m.groups()
        elif m := re.fullmatch(
            r"(?:the )?(?:company|organization|person|man|woman|artist|author|team) "
            r"(?:who|that|which) (\w+) (.+)",
            q,
        ):
            roles = [role for verb, role in _RELATIVES.items() if re.fullmatch(verb, m[1])]
            if not roles:
                return None
            q, noun = m[2], roles[0]
        elif m := re.fullmatch(r"(?:the )?(?:city|town) where (.+) was born", q):
            q, noun = m[1], "birthplace"
        elif m := re.fullmatch(r"(?:the )?(?:company|organization) where (.+) work(?:s|ed)", q):
            q, noun = m[1], "employer"
        else:
            q = re.sub("^" + _TYPE, "", q)
            break
        if noun in _GRAND:
            reverse.extend(reversed(_GRAND[noun]))
        else:
            reverse.append(_LABELS[noun])
    if 2 <= len(reverse) <= 5 and q:
        return q, reverse[::-1]
    return None


_MONTH = (
    r"(?:Jan(?:uary)?|Feb(?:ruary)?|Mar(?:ch)?|Apr(?:il)?|May|Jun(?:e)?|Jul(?:y)?|"
    r"Aug(?:ust)?|Sep(?:tember)?|Oct(?:ober)?|Nov(?:ember)?|Dec(?:ember)?)"
)
_DATE = (
    rf"(?:\d{{1,2}} {_MONTH} \d{{3,4}}|{_MONTH} \d{{1,2}},? \d{{3,4}}|"
    r"\d{4}-\d\d-\d\d|\d{3,4})"
)
_PREDICATES = {
    "birthplace": rf"born (?:(?:on |in )?{_DATE},? )?(?:in|at)|born {_DATE},",
    "deathplace": rf"died (?:(?:on |in )?{_DATE},? )?(?:in|at)|died {_DATE},",
    "burial": "buried (?:at|in)",
    "birth": "born(?: on| in)?",
    "death": "died(?: on| in)?",
    "founded": "founded|established",
    "headquarters": "headquartered in|based in|has its headquarters in",
    "location": "located in|situated in|a city in|a town in",
    "education": "studied at|graduated from|attended|educated at",
    "employer": "work(?:s|ed)? (?:at|for)|employed by",
    "country": "from|a citizen of",
    "spouse": "married(?: to)?",
    "husband": "(?:the )?wife of",
    "wife": "(?:the )?husband of",
    "father": "has (?:a )?father(?: named)?",
    "mother": "has (?:a )?mother(?: named)?",
    "ceo": "led by (?:its )?CEO",
    "capital": "has (?:its )?capital (?:in|at)",
    **{
        role: (
            rf"(?:{verb})(?: and (?:co-)?(?:written|produced|directed))?"
            rf"(?: (?:in|on) {_DATE})? by"
        )
        for role, verb in _ROLES.items()
    },
}


def _lead(title: str, part: str) -> str | None:
    """Allow middle names in the biographical lead of the exact linked article."""
    words = title.split()
    if len(words) != 2:
        return None
    name = rf"{re.escape(words[0])} (?:[\w.'-]+ ){{1,4}}{re.escape(words[1])}"
    if m := re.match(name + r"(?= ?\()", part, re.I):
        if all(word[0].isupper() for word in m[0].split()):
            return part[m.end() :].lstrip()
    return None


_BOUNDARY = r"[\n]|(?<!\b[A-Z])(?<!Jr)(?<!St)(?<!Dr)(?<!Mr)[.!?]\s+"
_CONFLICT = re.compile(
    r"\b(?:not|never|neither|nor|alleged(?:ly)?|disputed|disproved|rumou?red|reportedly|"
    r"possibl[ey]|perhaps|incorrect(?:ly)?|falsely|might|may have|denied|debunked|"
    r"withdraw(?:n|al)?|withdrew|retract(?:ed|ion)?|rescinded|revoked|refuted|ruled out|"
    r"corrected|correction|superseded|mistaken(?:ly)?|erroneous(?:ly)?|false|"
    r"unconfirmed|unverified|uncertain|unclear|unknown|doubtful|probably|presumably|"
    r"unsubstantiated|unproven|unreliable|contested|contradicted|discredited|wrong|"
    r"either|or|alternatively|rather than|instead of|versus)\b|n['’]t\b|[?/]",
    re.I,
)
_FOLLOWUP = re.compile(
    r"^(?:(?:but|however|later|subsequently)[, ]+)?"
    r"(?:(?:this|that|it|the (?:claim|statement|report|assertion|attribution|account|record))\b|"
    r".{1,60}\b(?:this|that|the previous) (?:claim|statement|report|assertion|record)\b|"
    r"(?:i|we|they|he|she) (?:later )?(?:retract|withdraw|withdrew|deny|denied|correct)|"
    r"(?:correction|retraction|withdrawn|retracted|corrected|or|alternatively)\b)",
    re.I,
)


def _statements(text: str):
    """Preserve a question mark or immediate correction lost by sentence splitting."""
    parts = re.split(f"({_BOUNDARY})", text)
    for i in range(0, len(parts), 2):
        part = _clean(parts[i]).rstrip(".")
        if not part:
            continue
        following = parts[i + 2].strip() if i + 2 < len(parts) else ""
        veto = (i + 1 < len(parts) and parts[i + 1].startswith("?")) or bool(
            _FOLLOWUP.match(following) and _CONFLICT.search(following)
        )
        yield part, veto


def _clauses(title: str, text: str, *, article: bool):
    """Only explicit subjects and field labels, never an arbitrary later mention."""
    antecedent = False
    for index, (part, veto) in enumerate(_statements(text)):
        if m := re.match(re.escape(title) + r"(?=\s|[':(,])", part, re.I):
            rest = part[m.end() :].lstrip(" :,")
            yield rest, veto
            if article and index == 0:
                antecedent = bool(
                    re.fullmatch(r"(?:\([^()]*\),? )?(?:was|is) (?:an?|the) [\w -]{1,155}", rest)
                ) and not re.search(
                    r"\b(?:who|by|with|married|son|daughter|child|brother|sister|father|"
                    r"mother|wife|husband|and [A-Z])\b",
                    rest,
                )
        elif article and index == 0 and (lead := _lead(title, part)):
            yield lead, veto
        elif article and index == 0 and re.match(r"^(?:He|She|It) ", part):
            yield part.split(" ", 1)[1], veto
        elif article and index == 1 and antecedent and re.match(r"^(?:He|She|It) ", part):
            yield part.split(" ", 1)[1], veto
        elif article and index == 1 and antecedent and re.match(r"^(?:His|Her) ", part):
            yield "'s " + part.split(" ", 1)[1], veto
        if article:
            # A semicolon might introduce a correction, not a new record.
            for item in re.split(rf";(?=\s*(?:{_NOUN})\s*:)", part, flags=re.I):
                if re.match(rf"(?:{_NOUN})\s*:", item.strip(), re.I):
                    yield item.strip(), veto


def _active(subject: str, text: str, key: str):
    """The object in an active-voice assertion must match the entire linked name."""
    verbs = [verb for verb, role in _RELATIVES.items() if role == key]
    if not verbs:
        return
    pattern = (
        rf"(.{{1,120}}?) (?:{'|'.join(verbs)}) (?:{_TYPE})?{re.escape(subject)}"
        rf"(?: (?:in|on) {_DATE})?"
    )
    denial = rf"\b(?:not|never|didn't) \w+ (?:{_TYPE})?{re.escape(subject)}(?!\w)"
    for part, veto in _statements(text):
        for item in part.split(";"):
            sentence = item.strip()
            if (veto or _CONFLICT.search(part)) and re.match(pattern + r"(?!\w)", sentence, re.I):
                yield ""
            elif re.search(denial, sentence, re.I):
                yield ""
            elif m := re.fullmatch(pattern, sentence, re.I):
                yield "" if re.search(r"[,;()]|\band\b", m[1], re.I) else m[1]


_MALE = r"(?:king|duke|count|lord|prince|emperor|sir|baron|earl|marquess)"
_FEMALE = r"(?:queen|duchess|countess|lady|princess|empress|baroness)"


def _parents(body: str, key: str):
    """Do not assume a parent is male merely because they are listed first."""
    m = re.match(
        r"(?:(?:the |a )?(?:(?:\w+ )?(?:son|daughter|child) of|born to)|parents were) (.+)",
        body,
        re.I,
    )
    if not m:
        return
    pair = re.split(r",? (?:and|by) ", m[1], maxsplit=1)
    if len(pair) == 2 and (
        spouse := re.match(
            r"(his|her) (?:(?:first|second|third) )?(?:wife|husband) (.+)", pair[1], re.I
        )
    ):
        yield pair[0] if (spouse[1].lower() == "his") == (key == "father") else spouse[2]
    else:
        gender = _MALE if key == "father" else _FEMALE
        for name in pair:
            if re.match(rf"(?:{gender} |[^,]+, {gender} )", name, re.I):
                yield name


def _competing_values(clause: str, key: str) -> bool:
    """Look for an alternative before dropping a date, parenthesis or subordinate clause."""
    if _CONFLICT.search(clause):
        return True
    if key in ("birthplace", "deathplace", "birth", "death", "burial", "founded"):
        if re.search(
            r"\b(?i:and|as well as|also|but) (?:(?i:in|at|on|born) |[A-Z\d])"
            r"|\d{3,4}[,;] (?:in |at )?[A-Z][\w -]+ (?:in|on) \d",
            clause,
        ):
            return True
        # Two assertions of the same event need not use an explicit 'or'.
        predicate = _PREDICATES[key]
        if len(re.findall(rf"\b(?:{predicate})(?=\s)", clause, re.I)) > 1:
            return True
    return False


def _tails(clause: str, key: str):
    # A different labelled field is not competing evidence about this edge.
    if m := re.match(rf"({_NOUN})\s*:", clause, re.I):
        if _LABELS.get(m[1].casefold()) != key:
            return
    # An unresolved assertion must also block a plausible value in another record.
    if _competing_values(clause, key):
        yield ""
        return
    label = _FIELDS[key]
    prefix = rf"(?:'s )?(?:{label})(?:\s*:\s*| (?:is|was) )"
    if m := re.match(prefix, clause, re.I):
        yield clause[m.end() :].split(";")[0]
        return
    if key in ("birth", "death"):
        if dates := re.match(
            rf"\((?:[^()]{{0,70}};)?\s*({_DATE})\s*[–—-]\s*({_DATE})"
            r"(?:,? in [\w ,'-]{1,70})?\)",
            clause,
            re.I,
        ):
            yield dates[1 if key == "birth" else 2]
            return
    if key not in _PREDICATES:
        return
    if key in ("death", "deathplace") and (
        death := re.match(r"^\(\s*born [^()]+?;\s*(died [^()]+)\)", clause, re.I)
    ):
        body = death[1]
    elif key in ("birth", "death", "birthplace", "deathplace") and re.match(
        r"^\(\s*(?:born|died) ", clause, re.I
    ):
        body = clause[1:].lstrip()
    else:
        body = re.sub(r"^(?:\([^()]*\),? ){1,2}", "", clause)
    body = re.sub(r"^(?:is|was|were|has been) ", "", body, count=1, flags=re.I)
    if key in ("birth", "death"):
        verb = "born" if key == "birth" else "died"
        if dated := re.match(
            rf"{verb} (?:in|at) [\w .,'-]{{1,90}}? (?:on|in) ({_DATE})(?:[.)]|$)",
            body,
            re.I,
        ):
            yield dated[1]
            return
    if key in ("father", "mother"):
        yield from _parents(body, key)
        if m := re.match(r"an? [\w -]+, (the (?:\w+ )?(?:son|daughter|child) of .+)", body):
            yield from _parents(m[1], key)
    if key in _ROLES:
        # A work description may intervene, but no relative clause/other agent.
        body = re.sub(
            r"^(?:an? |the )?(?:[\w/-]+ ){0,8}(?:film|movie|novel|book|song|series|magazine|"
            r"company|organization|business|newspaper|university|fanzine)"
            r"(?: (?:on|from|about) [\w -]{1,65},)?"
            r",? (?:written and )?",
            "",
            body,
            count=1,
            flags=re.I,
        )
    if m := re.match(rf"(?:{_PREDICATES[key]})\s+", body, re.I):
        yield body[m.end() :]


def _extract(tail: str, field: str, *, terminal: bool) -> str | None:
    key = field.removesuffix("_year")
    # Also covers values supplied by descriptive joins outside _tails.
    if _CONFLICT.search(tail):
        return None
    if key in _ROLES:
        tail = re.split(
            r" (?:and starring|and starred|and released|and published|and produced|"
            r"which stars|who|which) ",
            tail,
        )[0]
        if re.search(r",\s+[A-Z]", tail):
            return None
    if key in ("birth", "death", "founded"):
        if re.search(r"\b(?:or|approximately|possibly|circa|uncertain)\b", tail, re.I):
            return None
        match = re.match(rf"(?:on |in )?({_DATE})(?![\w-])", tail, re.I)
        if not match:
            return None
        date = match[1]
        return re.search(r"\d{3,4}", date)[0] if key != field else date
    value = re.split(
        r"\s+(?:in|on|at|from|before|after|during|where|who|which|by|and starring|"
        r"and died|and was)\s+|[();]|"
        r", (?![0-9]*(?:st |nd |rd |th )?(?:Duke|Count|Earl|Lord|Prince|Baron)\b)",
        tail,
    )[0]
    value = value.strip(" .,")
    if re.match(
        r"^(?:he|she|it|they|we|i|this|that|someone|unknown|none|unspecified)$", value, re.I
    ):
        return None
    if terminal and key in ("father", "mother", "wife", "husband"):
        value = value.split(", ")[0]
    if not value or len(value) > 120 or " and " in value or " or " in value:
        return None
    for token in value.split():
        if token in ("of", "de", "the", "van", "von", "da", "del", "no", "am", "an", "der"):
            continue
        if re.fullmatch(r"\d+(?:st|nd|rd|th)", token):
            continue
        if not token[0].isupper() or not re.fullmatch(r"[\w'.-]+,?", token):
            return None
    return value


def _minimum_cover(citations: list[set[str]]) -> list[str]:
    """Dynamic program over edge masks, bounded by 2**5 even with many duplicates."""
    masks: dict[str, int] = {}
    for index, sources in enumerate(citations):
        for source in sorted(sources):
            masks[source] = masks.get(source, 0) | (1 << index)
    covers: dict[int, list[str]] = {0: []}
    for source, mask in masks.items():
        for covered, choice in list(covers.items()):
            union = covered | mask
            if union not in covers or len(choice) + 1 < len(covers[union]):
                covers[union] = [*choice, source]
    return covers[(1 << len(citations)) - 1]


def chain(question: str, passages: list[dict]) -> dict | None:
    """Return a unique multi-edge answer and its support, or defer."""
    if not isinstance(question, str) or len(question) > 1000:
        return None
    titles = set()
    ids = set()
    for p in passages:
        if not isinstance(p, dict) or not all(
            isinstance(p.get(k), str) and p[k].strip() for k in ("id", "title", "text")
        ):
            return None
        if p["id"] in ids:
            return None
        ids.add(p["id"])
        titles.add(_clean(p["title"]).casefold())
    q = _clean(question)
    parsed = _path(q, titles)
    if parsed:
        return _follow(*parsed, passages)
    if re.search(r"\b(?:both|either|earlier|later|older|younger|versus|or)\b", q, re.I):
        return _compare_paths(q, passages)
    return _linked_description(q, passages)


def _follow(subject: str, path: list[str], passages: list[dict]) -> dict | None:
    citations = []
    seen = set()
    for index, field in enumerate(path):
        if subject in seen:
            return None
        seen.add(subject)
        facts = {}
        for p in passages:
            article = _clean(p["title"]).casefold() == subject
            key = field.removesuffix("_year")
            tails = list(_active(subject, p["text"], key))
            for clause, veto in _clauses(subject, p["text"], article=article):
                if veto:
                    return None
                tails.extend(_tails(clause, key))
            for tail in tails:
                value = _extract(tail, field, terminal=index == len(path) - 1)
                if value is None:
                    return None
                facts.setdefault(value.casefold(), (value, set()))[1].add(p["id"])
        if len(facts) != 1:
            return None
        subject, (answer, sources) = facts.popitem()
        citations.append(sources)
    return {"answer": answer, "citations": _minimum_cover(citations)}


def _compare_paths(question: str, passages: list[dict]) -> dict | None:
    """Compare *related* people's years only. Direct comparisons belong elsewhere."""
    roles = "|".join(_ROLES)
    m = re.fullmatch(
        rf"which \w+ (?:has (?:the )?|whose )({roles}) (?:who )?(?:is |was )?"
        r"(?:(born|died) (earlier|later|first)|(?:the )?(older|younger))"
        r"(?: than the other)?, (.+) or (.+)\?",
        question,
        re.I,
    )
    if not m:
        return None
    role = m[1].casefold()
    event = "death" if (m[2] or "").casefold() == "died" else "birth"
    earlier = (m[3] or m[4]).casefold() in {"earlier", "first", "older"}
    by_title = {_clean(p["title"]).casefold(): p["title"] for p in passages}
    sides = []
    for name in (m[5], m[6]):
        title = name.casefold()
        if title not in by_title:
            return None
        result = _follow(title, [role, event + "_year"], passages)
        if not result:
            return None
        sides.append((int(result["answer"]), by_title[title], result["citations"]))
    if sides[0][0] == sides[1][0]:
        return None
    winner = (min if earlier else max)(sides)
    return {"answer": winner[1], "citations": list(dict.fromkeys(sides[0][2] + sides[1][2]))}


# A second form of join: the question describes the destination rather than
# naming an attribute path. Require the same relation *at the mention* in the
# source, then verify the additional restrictions in the destination article.
_LINKS = (
    (
        r"cast|stars?|starred|starring|actors?|actress",
        r"(?:stars?|starring|cast includes)(?: the voices of)? [^.;:]{0,110}",
    ),
    (r"members?|part of", r"(?:members?|part) of (?:the )?"),
    (
        r"named after|namesake",
        r"(?:named after|named [^.;:]{1,60} after|in honor of) (?:[\w-]+ ){0,6}",
    ),
    (r"album", r"(?:studio )?album,? "),
    (r"episode", r"episode of (?:[\w-]+ ){0,10}"),
    (
        r"by|made|creator|artist",
        r"(?:album|book|novel|song|film|music|record) (?:is )?by (?:[\w-]+ ){0,4}",
    ),
    (
        r"role|played|appeared",
        r"(?:role|appeared|played) [^.;:]{0,60}\bin (?:the )?(?:film |movie |series )?",
    ),
    (r"contributor|contributed", r"(?:contributor|contributed) to (?:the )?"),
    *(
        (verb, rf"{verb} by (?:the )?")
        for verb in ("offered", "provided", "issued", "published", "released")
    ),
    (r"across from|opposite", r"(?:across from|opposite) (?:the )?"),
    (r"next to|adjacent to", r"(?:next to|adjacent to) (?:the )?"),
    (
        r"chair|professor|works|worked|teaches",
        r"(?:chair|professor|works|worked|teaches) [^.;:]{0,80}\bat (?:the )?",
    ),
    (r"author|authors", r"authors? [^;]{0,55}\bincluded [^.;:]{0,90}"),
)
_GROUP_FIELD = r"\b(?:member|part) of (?:what|which) (?!.*\b(?:that|which|who)\b)([\w -]{2,45})$"
_STOP = set(
    "the an a of with for this that these who whose where has had have was were is are as "
    "at in on and from did what which by to it his her their its one known currently".split()
)


def _tokens(text: str) -> list[str]:
    text = re.sub(r"['’]s\b|\.", "", text.casefold())
    return re.findall(r"\w+", text)


def _surface(p: dict) -> str:
    return re.sub(r" \([^()]*\)$", "", _clean(p["title"]))


def _link(question: str, anchor: str, source: str, name: str) -> bool:
    # Inspect the whole assertion, including qualifiers *after* a matching
    # name, before testing the relation immediately preceding the mention.
    for part, veto in _statements(source):
        if name.casefold() in part.casefold() and (veto or _CONFLICT.search(part)):
            return False
    found = re.finditer(rf"(?<!\w){re.escape(name)}(?!\w)", source, re.I)
    for m in found:
        context = source[max(0, m.start() - 185) : m.start()].rstrip('"“')
        if re.search(r"\b(?:not|never|denied|rumored|possibly|alleged)\b", context, re.I):
            continue
        sentence = re.split(r"(?<!\b\w)[.!?]\s+", source[: m.start()])[-1].lstrip('"“')
        # Do not borrow a relation from another subject later in the same article.
        if not (
            re.match(r"(?:He|She|It|His|Her|They|This|Earlier|Originally|As a)\b", sentence)
            or re.match(r"The [a-z]", sentence)
            or re.search(r", (?:it|he|she) \w+ ", sentence)
            or re.search(rf"\b{re.escape(anchor)}\b", sentence, re.I)
        ):
            continue
        for intent, cue in _LINKS:
            if not re.search(rf"\b(?:{intent})\b", question, re.I):
                continue
            hit = re.search(rf"\b{cue}$", context, re.I)
            if hit and not re.search(
                r"\b(?:directed|written|edited|produced|designed|composed) by\b", hit[0], re.I
            ):
                return True
    return False


def _lead_name(text: str) -> str | None:
    if m := re.match(r"([^(),]{3,65}?) \(born ", text):
        return _extract(m[1], "author", terminal=True)
    return None


def _bound_lead(target: str, text: str) -> bool:
    """A page title alone cannot make an unrelated sentence about its subject."""
    if re.match(
        rf'(?:the )?"?{re.escape(target)}"?(?: *[(,]| (?:or \w+ )?(?:was|is|has|are|were) )',
        text,
        re.I,
    ):
        return True
    if _lead(target.casefold(), text):
        return True
    return bool(
        _lead_name(text)
        and re.search(rf"(?:stage name|known as) {re.escape(target)}\b", text[:250], re.I)
    )


def _described_value(question: str, target: str, text: str) -> str | None:
    """Extract only an expressly requested field, not any nearby number or name."""
    if re.search(r"\b(?:real name|birth name)\b", question):
        if re.search(r"\b(?:stage name|professionally|better known as)\b", text, re.I):
            return _lead_name(text)
        return None
    if re.search(r"\b(?:birthday|date of birth)\b", question):
        if m := re.match(rf"[^()]{{1,80}}\((?:born )?({_DATE})(?:\s*[–—)-]|,)", text, re.I):
            return m[1]
        return None
    if re.search(r"\b(?:how large|area|size)\b", question):
        areas = re.findall(r"[\d,]+(?:\.\d+)? (?:sqft|sq mi|km²|square (?:feet|miles))\b", text)
        return areas[0] if len(areas) == 1 else None
    if "month" in question and "released" in question:
        opening = text.split(". ")[0]
        dates = re.findall(rf"\breleased (?:on|in) (?:\d+ )?({_MONTH})\b", opening, re.I)
        return dates[0] if len(dates) == 1 else None
    if "year" in question and re.search(r"\b(?:founded|established)\b", question):
        years = re.findall(
            r"(?:^|[.] | was )(?:founded|established) (?:in [\w -]{1,65}? )?in (\d{4})\b",
            text,
            re.I,
        )
        return years[0] if len(years) == 1 else None
    if m := re.search(_GROUP_FIELD, question):
        members = re.findall(
            rf"(?:members?|part|soloists?|singers?|players?) (?:in|of) "
            rf"(?:the )?{re.escape(m[1])} ([^.,;]+)",
            text,
            re.I,
        )
        if len(members) == 1:
            return _extract(members[0], "owner", terminal=True)
        return None
    for role, verbs in _ROLES.items():
        if m := re.search(rf"(?:^who (?:{verbs}) |(?:{verbs}) by (?:what|which) (.+)$)", question):
            qualifier = re.escape(m[1] or "")
            if qualifier:
                qualifier += " "
            value = re.match(
                rf"{re.escape(target)} (?:is|was) [^.;:]{{1,130}}? (?:{verbs}) by {qualifier}(.+)",
                text,
                re.I,
            )
            if value:
                return _extract(value[1].split(". ")[0], role, terminal=True)
            return None
    return None


def _constraints(terms: set[str], src: set[str], dst: set[str]) -> bool:
    """Reject forgotten modifiers, including dates, names and disambiguating roles."""
    missing = terms - src - dst
    if missing & {"starred", "stars", "cast", "starring"} and src & {
        "starred",
        "stars",
        "cast",
        "starring",
    }:
        missing -= {"starred", "stars", "cast", "starring"}
    if "episode" in src:
        missing.discard("featured")
    if src & {"role", "roles", "played"}:
        missing.discard("played")
    if "album" in src:
        missing.discard("containing")
    if "by" in src:
        missing.discard("made")
    if "association" in dst:
        missing.discard("organization")
    if dst & {"members", "member", "soloist", "soloists", "players", "singers"}:
        missing.discard("part")
    return not missing - {"how", "large", "area", "size", "real", "month", "year", "birthday"}


def _linked_description(question: str, passages: list[dict]) -> dict | None:
    q = question.casefold().rstrip("? ")
    if not re.search(r"\b(?:what|which|who|how)\b", q):
        return None
    if re.search(r"\b(?:not|except|never|without|other than|ignore)\b", q):
        return None
    words = " " + " ".join(_tokens(q)) + " "
    field_request = (
        re.search(
            r"\b(?:when|how|year|date|nationality|birthday|name|where|month|area|size)\b",
            q,
        )
        or re.search(_GROUP_FIELD, q)
        or any(
            re.search(rf"(?:^who (?:{verbs}) |(?:{verbs}) by (?:what|which) )", q)
            for verbs in _ROLES.values()
        )
    )
    candidates = set()
    for source in passages:
        anchor = " " + " ".join(_tokens(_surface(source))) + " "
        if anchor not in words or not set(anchor.split()) - _STOP:
            continue
        source_text = _clean(source["text"])
        for dest in passages:
            target = _surface(dest)
            if source is dest or len(target) < 3 or target.casefold() in q:
                continue
            if not _link(q, _surface(source), source_text, target):
                continue
            text = _clean(dest["text"])
            if not _tokens(target) or not _bound_lead(target, text):
                continue
            src = set(_tokens(source_text))
            dst = set(_tokens(text[:600]))
            terms = set(words.replace(anchor, " ").split()) - _STOP
            if not _constraints(terms, src, dst):
                continue
            # Do not veto a description because of an unrelated later sentence.
            if any(
                (veto or _CONFLICT.search(part))
                and (index == 0 or terms.intersection(_tokens(part)))
                for index, (part, veto) in enumerate(_statements(text))
            ):
                continue
            answer = _described_value(q, target, text)
            if answer is None:
                # For an identity question, the linked biography must supply new
                # identifying attributes. Merely sharing names is not sufficient.
                if field_request:
                    continue
                content = terms - {"cast", "stars", "starred", "starring", "featured", "role"}
                unique = (content & dst) - src
                if not unique or len(content & dst) < 2:
                    continue
                answer = target
            candidates.add((answer, source["id"], dest["id"]))
    if len(candidates) != 1:
        return None
    answer, first, second = candidates.pop()
    return {"answer": answer, "citations": [first, second]}
