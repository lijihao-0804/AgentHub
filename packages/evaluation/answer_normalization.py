"""Shared answer normalization + hashing for NORMALIZED_MATCH.

Kept in one module so the runtime (which only persists hashes, never answer text)
and the evaluator (which scores) compute the SAME normalized hash. Inner punctuation
and digits are preserved so numeric/structured answers are not collapsed.

Normalizers are versioned and dispatched through a registry: a future v2 rule must be
added as its own frozen function so historical v1 results still recompute with v1.
"""

from __future__ import annotations

import re

from packages.core.canonical.json_hash import canonical_json_hash

NORMALIZER_VERSION = "answer-normalize-v1"

_OUTER_PUNCTUATION = "。．.!！?？,，;；:：、\"'“”‘’()（）[]【】"


def _normalize_v1(text: str) -> str:
    folded = re.sub(r"\s+", "", str(text).casefold())
    return folded.strip(_OUTER_PUNCTUATION)


def _normalize_v2(text: str) -> str:
    # v2 preserves inner digits/spaces/units; only trims outer whitespace/punctuation so
    # "1 5" never collapses to "15". Numeric equivalence is a separate scorer.
    return str(text).strip(_OUTER_PUNCTUATION).strip()


def _normalize_v3(text: str) -> str:
    """v3 keeps a leading decimal point and strips outer whitespace/punctuation safely.

    v2 stripped '.' as outer punctuation, so ".5" collapsed to "5". v3 only removes a
    dot at an edge when it is not the decimal point of a number.
    """
    value = str(text).strip()
    while value and value[0] in _OUTER_PUNCTUATION:
        if value[0] in ".．" and len(value) > 1 and value[1].isdigit():
            break
        value = value[1:]
    while value and value[-1] in _OUTER_PUNCTUATION:
        if value[-1] in ".．" and len(value) > 1 and value[-2].isdigit():
            break
        value = value[:-1]
    return value.strip()


NORMALIZER_REGISTRY: dict[str, callable] = {
    "answer-normalize-v1": _normalize_v1,
    "answer-normalize-v2": _normalize_v2,
    "answer-normalize-v3": _normalize_v3,
}


def normalize_answer_text(text: str, version: str = NORMALIZER_VERSION) -> str:
    try:
        normalizer = NORMALIZER_REGISTRY[version]
    except KeyError as exc:
        raise ValueError(f"UNKNOWN_NORMALIZER_VERSION:{version}") from exc
    return normalizer(text)


def normalized_answer_hash(text: str, version: str = NORMALIZER_VERSION) -> str:
    return canonical_json_hash(
        {"normalizer_version": version, "normalized": normalize_answer_text(text, version)}
    )
