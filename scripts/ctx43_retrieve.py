"""Offline fixed replay and per-call lexical retrieval over authorized events."""

import re
import sqlite3
import unicodedata
from contextlib import closing

_PROTECTED = frozenset({"user", "policy", "state"})
_WORDS = re.compile(r"[a-z0-9]+(?:[-_.][a-z0-9]+)*|[\u3400-\u9fff]+")


def _terms(text: str) -> list[str]:
    """Keep identifiers intact and split unsegmented Chinese into bigrams."""
    terms = []
    for word in _WORDS.findall(unicodedata.normalize("NFKC", text).casefold()):
        if word.isascii() or len(word) == 1:
            terms.append(word)
        else:
            terms.extend(word[i : i + 2] for i in range(len(word) - 1))
    return terms


def _search(db: sqlite3.Connection, terms: set[str]) -> list[int]:
    if not terms:
        return []
    # Both documents and queries use one hex token per term. Punctuation in
    # identifiers stays significant and no user text enters the MATCH grammar.
    query = " OR ".join(f'"{term.encode().hex()}"' for term in sorted(terms))
    rows = db.execute(
        "SELECT rowid FROM docs WHERE docs MATCH ? ORDER BY bm25(docs), rowid DESC",
        (query,),
    )
    return [row[0] for row in rows]


def retrieve(
    events: list[dict], *, target: str, question: str, mode: str, limit: int = 5
) -> tuple[list[dict], list[dict]]:
    """Callers authorize first. Return chronological candidates and selected events."""
    if mode == "fixed":
        return list(events), list(events)
    if mode != "live" or type(limit) is not int or limit < 0:
        raise ValueError("Expected live or fixed mode and a non-negative integer limit")

    protected = {i for i, event in enumerate(events) if event["kind"] in _PROTECTED}
    documents = [_terms(event["text"]) for event in events]
    anchors = set(_terms(target))
    query = anchors | set(_terms(question))
    with closing(sqlite3.connect(":memory:")) as db:
        db.execute("PRAGMA temp_store = MEMORY")
        db.execute("CREATE VIRTUAL TABLE docs USING fts5(terms)")
        db.executemany(
            "INSERT INTO docs(rowid, terms) VALUES (?, ?)",
            ((i, " ".join(t.encode().hex() for t in doc)) for i, doc in enumerate(documents)),
        )
        direct = set(_search(db, anchors))
        # One expansion hop through explicit alphanumeric references in
        # target hits only. Neither event IDs nor unrelated hits seed a hop.
        links = {
            term
            for i in direct
            for term in documents[i]
            if term.isascii() and re.search("[a-z]", term) and re.search("[0-9]", term)
        } - anchors
        linked = set(_search(db, links)) - direct
        ranked = _search(db, query | links)

    # Stable tiering retains BM25 order within target, linked and lexical hits.
    ranked.sort(key=lambda i: 0 if i in direct else 1 if i in linked else 2)
    candidates = protected.union(ranked)
    selected = protected.union([i for i in ranked if i not in protected][:limit])
    return [events[i] for i in sorted(candidates)], [events[i] for i in sorted(selected)]
