"""Choose an answer contract once, before generation, for an admitted public window.

A yes/no or forced choice need not be a literal substring. Keep the original
structured reader for explicit, separately grounded alternatives. Do not infer
the routing decision from an evaluator label, a source ID or an earlier output.
"""

from __future__ import annotations

from benchmarks.public_rag.answer_projection import (
    _POLAR,
    Reading,
    _contains,
    _name,
    _tokens,
    _words,
)
from benchmarks.public_rag.paired_answers import Pair


def contract(reading: Reading) -> str:
    question = reading.question.strip()
    terms = _tokens(question)
    if not (_POLAR.match(question) or "or" in terms):
        return "projected"
    names = [_name(p) for p in reading._passages()]
    found = [name for name in names if _words(name) and _contains(terms, name)]
    if len(found) != 2:
        return "projected"
    a, b = found
    if _contains(a, b) or _contains(b, a):
        return "projected"
    from benchmarks.public_rag.answer_witness import _named_pair, _Undetermined, witness

    docs = reading._passages()
    try:
        _named_pair(question, docs)
    except _Undetermined:
        return "projected"
    if witness(question, docs):
        return "projected"
    return "C"


def messages(pair: Pair, *, window: int, reserve: int) -> list[dict]:
    return pair.messages(contract(pair.reading), window=window, reserve=reserve)


def finish(pair: Pair, text: str, *, stopped: bool):
    return pair.finish(contract(pair.reading), text, stopped=stopped)
