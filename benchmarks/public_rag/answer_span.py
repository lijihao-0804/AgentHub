"""Optional, extractive cleanup for an already validated, non-abstaining reader reply.

Return an exact slice, never generate a value or supply missing citations. The caller
keeps the original reply and its evidence whenever the result is None.
"""

import re
from itertools import permutations

_UNCERTAIN = re.compile(
    r"\b(?:unknown|uncertain|unclear|possibly|probably|perhaps|maybe|apparently|"
    r"allegedly|insufficient|cannot|unanswerable|not|neither|except|unless|"
    r"disputed|unconfirmed|unavailable|undetermined|might|could|may)\b",
    re.I,
)


def _quoted_value(question: str, answer: str, text: str) -> str | None:
    """Drop only the repeated subject and copula, not any part of its complement."""
    question_match = re.fullmatch(r"What (is|was) ([^?.!;:\n]{1,150})\?", question, re.I)
    if not question_match:
        return None
    verb, subject = question_match.groups()
    prefix = f"{subject} {verb} "
    if answer[: len(prefix)].lower() != prefix.lower():
        return None
    # A single, complete assertion must also be present verbatim in the citation.
    anchor = r"(?:^|[.!?]\s+)"
    if len(re.findall(anchor + re.escape(prefix), text, re.I)) != 1:
        return None
    if not re.search(anchor + re.escape(answer) + r"(?=\s|$)", text):
        return None
    if not answer.endswith(".") or _UNCERTAIN.search(answer):
        return None
    value = answer[len(prefix) : -1]
    if not re.fullmatch(r"[\w€$£][\w ,/%°€$£+–-]{0,99}", value) or value != value.strip():
        return None
    if re.search(
        r"\b(?:no|none|missing|n/a|undisclosed|unspecified|unanswered|unreported)\b", value, re.I
    ):
        return None
    return value


def _lead(title: str, text: str) -> str:
    # Use only the title subject's own introductory clause. Disambiguators need
    # not appear in prose; parenthetical dates or aliases may intervene.
    name = re.sub(r" \([^()]+\)$", "", title)
    if not name or text[: len(name)].lower() != name.lower():
        return ""
    clause = text[len(name) :]
    if not clause.startswith((" ", ",", "(")):
        return ""
    if _UNCERTAIN.search(clause.split(".")[0]):
        return ""
    while True:
        stripped = re.sub(r"\([^()]*\)", "", clause)
        if stripped == clause:
            break
        clause = stripped
    clause = re.sub(r"^\s+or [\w-]+(?=\s+(?:is|was) )", "", clause)
    clause = re.sub(r"^, (?:brother|sister|son|daughter) of [\w -]+, ", "", clause)
    return " ".join(clause.strip(" ,").split())


def _shared_attribute(title: str, text: str, value: str, located: bool) -> bool:
    lead = _lead(title, text)
    term = re.escape(value)
    if _UNCERTAIN.search(lead.split(".")[0]):
        return False
    if located:
        # Require a locative complement, not just a country mentioned somewhere.
        pattern = (
            rf"is (?:located |(?:a|an) [\w-]+ )?in "
            rf"(?:(?:the )?[A-Z][\w -]{{0,64}} of )?{term}"
        )
        return bool(re.match(pattern + r"(?=[.]|$| which\b)", lead))
    # A single demonym in the subject's biographical lead. Never split a
    # compound nationality or convert it to the name of a country.
    return bool(re.match(rf"(?:is|was) (?:a|an) {term} (?!and |or )[a-z]", lead))


def _directed_by(film: tuple[str, str], person: str) -> bool:
    lead = _lead(*film).split(".")[0]
    return lead.count("directed by ") == 1 and bool(
        re.search(r"\bdirected by " + re.escape(person) + r"(?=$| in\b| and starring\b)", lead)
    )


def _confirmed_pair(question: str, answer: str, records: list[tuple[str, str]]) -> bool:
    """Check only a redundant affirmative explanation; never infer a polarity."""
    match = re.fullmatch(
        r"(?i:yes, both( directors)? are )((?:located )?in )?([A-Z][^\W\d_]+)\.?", answer
    )
    if not match:
        return False
    directors, location, value = match.groups()
    if len(records) != (4 if directors else 2) or (directors and location):
        return False
    if not location and not value.endswith(("an", "ese", "ish", "ic", "i")):
        return False
    q = question.lower()
    for left, right, *people in permutations(records):
        a, b = left[0].lower(), right[0].lower()
        if directors:
            if q not in {
                f"are the directors of films {a} and {b} both from the same country?",
                f"are the directors of both films {a} and {b} from the same country?",
                f"do both directors of films {a} and {b} have the same nationality?",
            }:
                continue
            if not all(
                _directed_by(film, person[0])
                for film, person in zip((left, right), people, strict=True)
            ):
                continue
        elif location:
            if q not in {
                f"are {a} and {b} both located in the same country?",
                f"are {a} and {b} in the same country?",
            }:
                continue
        elif q not in {
            f"does {a} have the same nationality as {b}?",
            f"do {a} and {b} have the same nationality?",
        }:
            continue
        witnesses = people or [left, right]
        if all(_shared_attribute(t, s, value, bool(location)) for t, s in witnesses):
            return True
    return False


def shorten(question: str, passages: list[dict], answer: str, citations: list[str]) -> str | None:
    """Return a shorter literal answer only when its cited witnesses are unambiguous."""
    if not isinstance(question, str) or not isinstance(answer, str) or not answer.strip():
        return None
    if (
        not isinstance(passages, list)
        or not isinstance(citations, list)
        or not 1 <= len(citations) <= 4
    ):
        return None
    if not all(isinstance(c, str) and c.strip() for c in citations):
        return None
    if len(set(citations)) != len(citations) or len(answer) > 512 or len(question) > 4096:
        return None
    by_id = {}
    for p in passages:
        if not isinstance(p, dict):
            return None
        key, title, text = p.get("id"), p.get("title"), p.get("text", p.get("body"))
        if "body" in p and text != p["body"]:
            return None
        if not all(isinstance(v, str) and v.strip() for v in (key, title, text)):
            return None
        if key in by_id:
            return None
        by_id[key] = (title, text)
    if not set(citations) <= by_id.keys():
        return None
    records = [by_id[c] for c in citations]
    if any(len(t) > 512 or len(s) > 4096 for t, s in records):
        return None
    if len({title.casefold() for title, _ in records}) != len(records):
        return None
    if len(records) == 1:
        return _quoted_value(question, answer, records[0][1])
    if _confirmed_pair(question, answer, records):
        return answer[:3]
    return None
