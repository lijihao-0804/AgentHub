"""Shared answer normalization + hashing for NORMALIZED_MATCH.

Kept in one module so the runtime (which only persists hashes, never answer text)
and the evaluator (which scores) compute the SAME normalized hash. Inner punctuation
and digits are preserved so numeric/structured answers are not collapsed.
"""

from __future__ import annotations

import re

from packages.core.canonical.json_hash import canonical_json_hash

NORMALIZER_VERSION = "answer-normalize-v1"

_OUTER_PUNCTUATION = "。．.!！?？,，;；:：、\"'“”‘’()（）[]【】"


def normalize_answer_text(text: str) -> str:
    folded = re.sub(r"\s+", "", str(text).casefold())
    return folded.strip(_OUTER_PUNCTUATION)


def normalized_answer_hash(text: str, version: str = NORMALIZER_VERSION) -> str:
    return canonical_json_hash(
        {"normalizer_version": version, "normalized": normalize_answer_text(text)}
    )
