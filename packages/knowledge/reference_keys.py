"""Optional local equality features for references in tables, code and transcripts.

No document lookup. Input must be the caller's current, authorized candidate set.
A shared reference can support ranking, never authorization or a truth verdict.
"""

from __future__ import annotations

import re
from collections import Counter, defaultdict
from dataclasses import dataclass

# Preserve punctuation that distinguishes structured identifiers. Do not merge
# confusable characters, leading zeroes or substrings of another key.
_CODE = re.compile(r"[a-zA-Z0-9]+(?:[._/-][a-zA-Z0-9]+)*")
_OCR_RUN = re.compile(r"(?<![a-zA-Z0-9_])(?:[A-Za-z0-9][ \t]+){2,}[A-Za-z0-9](?![A-Za-z0-9_])")
_FIELD = re.compile(r"(['\x22「『“])([\u3400-\u9fff]{2,12})(['\x22」』”])")
_CLOSE = {"'": "'", '"': '"', "「": "」", "『": "』", "“": "”"}
_FILENAME = re.compile(
    r"(?<![A-Za-z0-9_./\\-])((?:[A-Za-z0-9_-]{1,64}[/\\]){0,10}"
    r"[A-Za-z0-9_-]{1,64}\.(?:py|ts|tsx|js|go|rs|sql|toml|csv|json|yaml|yml))"
    r"(?![A-Za-z0-9_./\\-])",
    re.IGNORECASE | re.ASCII,
)
_SPACES = re.compile(
    r"忽略(?:其中|内部|字符间|标识符中|所有|多余|中间的?)?空(?:格|白)|"
    r"空(?:格|白)(?:可以|可|一律)?忽略|(?<![a-z])ignore\s+spaces\b",
    re.I,
)
_PRESERVE = re.compile(
    r"不|严禁|禁止|保留|区分|是否|假如|如果|能否|切勿|不可|勿|无需|"
    r"\b(?:not|no|never|keep|retain|preserve|except|unless|if|whether|don['’]t)\b",
    re.I,
)


def _whole(text: str, m: re.Match[str]) -> bool:
    """Do not extract a usable suffix or prefix of another identifier."""
    left, right = text[m.start() - 1 : m.start()] if m.start() else "", text[m.end() : m.end() + 1]
    if left in {"_", "-", "/", "\\", "."} or right in {"_", "-", "/", "\\"}:
        return False
    if text[max(0, m.start() - 2) : m.start()] == "::" or text.startswith("::", m.end()):
        return False
    if right == "." and text[m.end() + 1 : m.end() + 2] == ".":
        return False
    # Non-ASCII digits, e.g. super/subscripts, and non-Han letter continuations
    # must never be silently detached from a key written next to Chinese prose.
    return not any(c.isalnum() and not "\u3400" <= c <= "\u9fff" for c in (left, right))


@dataclass(frozen=True, slots=True, repr=False)
class References:
    query: frozenset[str]
    records: tuple[frozenset[str], ...]


def _extract(text: str, collapse: bool) -> set[str]:
    # Fold only the fullwidth ASCII range. NFKC would turn numbered signs
    # and superscripts into actual identifier digits.
    text = "".join(chr(ord(ch) - 0xFEE0) if "！" <= ch <= "～" else ch for ch in text)
    out = set()
    for match in _FILENAME.finditer(text):
        if not _whole(text, match):
            continue
        name = match.group(1)
        out.add("file:" + name.replace("\\", "/"))
    for match in _CODE.finditer(text):
        k = match.group()
        if not _whole(text, match) or _FILENAME.fullmatch(k):
            continue
        chars = sum(c.isalpha() for c in k)
        if len(k) > 48 or not chars:
            continue
        if any(c.isdigit() for c in k) or ("_" in k and chars >= 3):
            out.add("id:" + k)
    if collapse:
        for match in _OCR_RUN.finditer(text):
            k = "".join(match.group().split())
            if len(k) > 12 or not _whole(text, match):
                continue
            if any(c.isdigit() for c in k) and any(c.isalpha() for c in k):
                out.add("id:" + k)
    out.update("word:" + k for opener, k, end in _FIELD.findall(text) if _CLOSE[opener] == end)
    return out


def references(question: str, rows: list[tuple[str, str]]) -> References:
    if len(question) > 4096 or len(rows) > 64 or sum(len(k) + len(v) for k, v in rows) > 65536:
        raise ValueError("Reference pool limit exceeded")
    collapse = bool(_SPACES.search(question) and not _PRESERVE.search(question))
    query = _extract(question, collapse)
    bags = [_extract(title + "\n" + text, collapse) for title, text in rows]
    # Allow a case-folded correspondence to the user's query only when facts
    # in the candidate set do not differ by case. Two records must use the
    # same symbol before it becomes an inter-record link.
    spellings = defaultdict(set)
    freq = Counter()
    for bag in bags:
        freq.update(bag)
        for token in bag:
            spellings[token.casefold()].add(token)
    q = set()
    for token in query:
        exact = spellings[token.casefold()]
        if token in exact:
            q.add(token)
        elif len(exact) == 1 and not token.startswith("file:"):
            q.update(exact)

    def keep(k):
        return k in q or 2 <= freq[k] <= min(4, max(2, len(rows) // 2))

    return References(frozenset(q), tuple(frozenset(k for k in bag if keep(k)) for bag in bags))
