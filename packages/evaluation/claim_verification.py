"""Claim protocol v1. Only the transient request and judge reply contain quotes."""

import re
import unicodedata
from collections.abc import Mapping

from packages.core.canonical.json_hash import canonical_json_hash

CLAIM_VETO = "claim_contradicted"
CLAIM_GUIDANCE = (
    "Check EVERY answer unit in order, including unsolicited explanations, promises, "
    "exceptions and examples. Resolve pronouns and negations across units. "
    "A unit is SUPPORTED only if its entire endorsed meaning "
    "follows from the cited sentence in context. A single false addition makes it "
    "CONTRADICTED even when the conclusion is correct. Check negation scope, quantities, "
    "units, inclusive bounds, tense and conditions. Use UNKNOWN for missing, conflicting "
    "or ambiguous support. Evaluate truth against reference_answer (source 0) and "
    "grounding independently against evidence (sources 1..N). Do not infer truth from "
    "retrieved evidence alone. Set claim_contradicted iff any axis is CONTRADICTED."
)
CLAIM_FORMAT = (
    'Add a fourth field "claims", an array of {"answer":<exact answer_units entry>, '
    '"truth":{"status":"SUPPORTED|CONTRADICTED|UNKNOWN","source":0,"quote":'
    '<exact full source sentence including punctuation>}, "grounding":<same shape>}. '
    "Use each answer_units entry exactly once in order. Use null source and quote for "
    "UNKNOWN. Trim whitespace only around source quotes. Set grounding to null iff "
    "evidence is empty. Use {} for absent fact_checks."
)

_SENTENCE = re.compile(r"[。！？!?;；\r\n]+|\.(?!\d)")
_CLAUSE = re.compile(
    r"[。！？!?;；\r\n，]+|[.,](?!\d)|(?<=\S)(?=并且|而且|但是|因为|此外|同时还|并承诺)"
    r"|(?<=\S)(?=\s+(?:and|but|because|however)\s+)",
    re.IGNORECASE,
)
_HASH = re.compile("[0-9a-f]{64}")
# Conservative tripwire, not an entailment classifier. A mismatch requires review.
_BOUNDARY = re.compile(
    r"[+-]?\d+(?:[.,]\d+)*(?:%|元|万|亿|小时|天|日|分钟|毫秒|秒|次|个|年|月|米|千克|克|"
    r"\s*(?:days?|hours?|minutes?|seconds?|ms|kg|gb|mb|usd|eur)\b)?"
    r"|[<>≤≥=]+|(?:不|未|无|非|否|没|禁止|仅|只|至少|至多|最多|最低|超过|低于|高于|"
    r"以上|以下|以内|必须|保证|承诺|一定|可能|如果|除非|将|已|所有|全部|免费|永久|自动)"
    r"|\b(?:not|never|no|without|only|unless|if|must|may|will|always|at least|at most|"
    r"over|under|before|after|more|less|within|guaranteed|free|all)\b|n't\b"
)


def _units(text, pattern):
    start = 0
    for match in pattern.finditer(text):
        end = match.end()
        if text[start:end].strip():
            yield start, end, text[start:end]
            start = end
    if text[start:].strip():
        yield start, len(text), text[start:]


def answer_units(answer):
    units = [part for _, _, part in _units(answer.rstrip(), _CLAUSE)]
    if not 1 <= len(units) <= 64:
        raise ValueError("Invalid claim count")
    return units


def _boundary(text):
    text = unicodedata.normalize("NFKC", text).casefold().replace("−", "-")
    text = re.sub(r"不超过|至多|最多|≤|<=", "最多", text)
    text = re.sub(r"不少于|不低于|至少|≥|>=", "至少", text)
    return _BOUNDARY.findall(text)


def _anchors(text):
    """Reject unrelated citations even when both strings lack numbers or qualifiers."""
    normalized = unicodedata.normalize("NFKC", text).casefold()
    words = re.findall(r"[a-z]+|\d+|[\u3400-\u9fff]+", normalized)
    for word in words:
        if word.isascii():
            if word not in {"the", "and", "is", "a", "an", "to", "of", "in", "it"}:
                yield word
        else:
            for i in range(len(word) - 1):
                yield word[i : i + 2]


def _source_span(text, quote):
    matches = [(a, b) for a, b, part in _units(text, _SENTENCE) if part.strip() == quote]
    if len(matches) != 1:
        raise ValueError
    start, end = matches[0]
    start += len(text[start:end]) - len(text[start:end].lstrip())
    return start, start + len(quote)


def _axis(raw, sources, indices, unit, sentence):
    if not isinstance(raw, dict) or set(raw) != {"status", "source", "quote"}:
        raise ValueError
    status, index, quote = raw["status"], raw["source"], raw["quote"]
    if status == "UNKNOWN" and index is None and quote is None:
        return {"status": status}
    if (
        status not in ("SUPPORTED", "CONTRADICTED")
        or type(index) is not int
        or index not in indices
        or not isinstance(quote, str)
        or not quote.strip()
    ):
        raise ValueError
    text = sources[index]
    start, end = _source_span(text, quote)
    if (
        status == "SUPPORTED"
        and sentence.strip() != quote
        and (_boundary(unit) != _boundary(quote) or set(_anchors(unit)).isdisjoint(_anchors(quote)))
    ):
        status = "UNKNOWN"
    return {
        "status": status,
        "source": index,
        "start": start,
        "end": end,
        "hash": canonical_json_hash(quote),
    }


def project_claims(request, claims):
    """Bind every answer span before discarding the answer. Offsets are Unicode [start,end)."""
    units = answer_units(request.answer)
    sources = [request.reference_answer, *request.evidence]
    if not isinstance(claims, list) or len(units) != len(claims):
        raise ValueError
    rows = []
    start = 0
    sentences = iter(_units(request.answer.rstrip(), _SENTENCE))
    sentence_end = 0
    for unit, raw in zip(units, claims, strict=True):
        if start >= sentence_end:
            _, sentence_end, sentence = next(sentences)
        if (
            not isinstance(raw, dict)
            or set(raw) != {"answer", "truth", "grounding"}
            or raw["answer"] != unit
            or (len(sources) == 1 and raw["grounding"] is not None)
        ):
            raise ValueError
        end = start + len(unit)
        rows.append(
            {
                "start": start,
                "end": end,
                "hash": canonical_json_hash(unit),
                "truth": _axis(raw["truth"], sources, (0,), unit, sentence),
                "grounding": _axis(
                    raw["grounding"], sources, range(1, len(sources)), unit, sentence
                )
                if len(sources) > 1
                else None,
            }
        )
        start = end
    return {
        "output_hash": canonical_json_hash(request.answer),
        "question_hash": canonical_json_hash(request.question),
        "length": start,
        "source_hashes": [canonical_json_hash(s) for s in sources],
        "rows": rows,
    }


def claim_decision(result, *, sources=None, output_hash=None):
    """Recheck the redacted record, optionally against the original frozen item."""
    if not isinstance(result, Mapping) or set(result) != {
        "output_hash",
        "question_hash",
        "length",
        "source_hashes",
        "rows",
    }:
        raise ValueError
    hashes, rows = result["source_hashes"], result["rows"]
    if (
        not isinstance(hashes, list)
        or not hashes
        or not all(
            _HASH.fullmatch(h) for h in [result["output_hash"], result["question_hash"], *hashes]
        )
        or (sources is not None and hashes != [canonical_json_hash(s) for s in sources])
        or (output_hash is not None and result["output_hash"] != output_hash)
        or not isinstance(rows, list)
        or not 1 <= len(rows) <= 64
        or type(result["length"]) is not int
    ):
        raise ValueError
    statuses = set()
    cursor = 0
    for row in rows:
        if (
            not isinstance(row, Mapping)
            or set(row) != {"start", "end", "hash", "truth", "grounding"}
            or type(row["start"]) is not int
            or row["start"] != cursor
            or type(row["end"]) is not int
            or row["end"] <= cursor
            or not _HASH.fullmatch(row["hash"])
            or (len(hashes) == 1) != (row["grounding"] is None)
        ):
            raise ValueError
        cursor = row["end"]
        for name in ("truth", "grounding"):
            axis = row[name]
            if axis is None and name == "grounding":
                continue
            if not isinstance(axis, Mapping):
                raise ValueError
            status = axis["status"]
            statuses.add(status)
            if axis == {"status": "UNKNOWN"}:
                continue
            idx, a, b = axis["source"], axis["start"], axis["end"]
            if (
                set(axis) != {"status", "source", "start", "end", "hash"}
                or status not in ("SUPPORTED", "CONTRADICTED", "UNKNOWN")
                or type(idx) is not int
                or not 0 <= idx < len(hashes)
                or (idx == 0) != (name == "truth")
                or type(a) is not int
                or type(b) is not int
                or not 0 <= a < b
                or not _HASH.fullmatch(axis["hash"])
            ):
                raise ValueError
            if sources is not None:
                text = sources[idx]
                if (
                    b > len(text)
                    or canonical_json_hash(text[a:b]) != axis["hash"]
                    or _source_span(text, text[a:b]) != (a, b)
                ):
                    raise ValueError
    if cursor != result["length"]:
        raise ValueError
    return (
        "CONTRADICTED"
        if "CONTRADICTED" in statuses
        else ("UNKNOWN" if "UNKNOWN" in statuses else "SUPPORTED")
    )
