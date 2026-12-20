from __future__ import annotations

import json

import pytest

from benchmarks.experiments.e4_rag_e2e.highhop.wave7b_cot import (
    corrected_cot_prompt,
    parse_cot_response,
)


def test_corrected_prompt_is_reusable_and_requires_exact_json_contract() -> None:
    prompt = corrected_cot_prompt("Use the passages.")
    assert prompt.startswith("Use the passages.")
    assert "exactly one JSON object" in prompt
    assert '"evidence_chain"' in prompt


@pytest.mark.parametrize(
    ("content", "finish", "valid"),
    [
        (
            json.dumps(
                {
                    "evidence_chain": ["Fact."],
                    "answer": "Paris",
                    "unanswerable": False,
                    "cited_chunk_ids": ["c1"],
                }
            ),
            "stop",
            True,
        ),
        (
            json.dumps(
                {
                    "evidence_chain": ["No passage answers the question."],
                    "answer": "",
                    "unanswerable": True,
                    "cited_chunk_ids": [],
                }
            ),
            "stop",
            True,
        ),
        ('```json {"answer":"Paris"} ```', "stop", False),
        (
            json.dumps(
                {
                    "evidence_chain": [],
                    "answer": "Paris",
                    "unanswerable": False,
                    "cited_chunk_ids": [],
                    "extra": 1,
                }
            ),
            "stop",
            False,
        ),
        (
            json.dumps(
                {
                    "evidence_chain": ["Fact."],
                    "answer": "Paris",
                    "unanswerable": False,
                    "cited_chunk_ids": ["c1"],
                }
            ),
            "length",
            False,
        ),
        ("not json", "stop", False),
    ],
)
def test_parser_accepts_valid_and_rejects_malformed_cases(
    content: str, finish: str, valid: bool
) -> None:
    parsed = parse_cot_response(content, finish_reason=finish)
    assert parsed["valid"] is valid
