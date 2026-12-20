from __future__ import annotations

import json

from benchmarks.experiments.e4_rag_e2e.wave7_6_7b_bis_paid_runner import (
    ARMS,
    CAP_CNY,
    _answer,
    output_schema,
)


def test_schema_is_three_arm_and_billing_is_durable() -> None:
    schema = output_schema()
    assert schema["schema"] == "wave7.6-7b-bis-three-arm-v1"
    assert schema["arms"] == list(ARMS) == ["R6b_base", "R6b_cot", "R6b_think"]
    assert "attempts.jsonl" in schema["files"]
    assert CAP_CNY == 3


def test_cot_arm_uses_strict_wave7b_parser() -> None:
    receipt = {
        "finish_reason": "stop",
        "content": json.dumps(
            {
                "evidence_chain": ["The passage states Paris."],
                "answer": "Paris",
                "unanswerable": False,
                "cited_chunk_ids": ["c1"],
            }
        ),
    }
    answer, flags = _answer(receipt, "R6b_cot")
    assert answer == "Paris"
    assert flags["valid_output_schema"] is True


def test_cot_arm_rejects_missing_evidence_chain() -> None:
    answer, flags = _answer(
        {"finish_reason": "stop", "content": '{"answer":"Paris","unanswerable":false}'},
        "R6b_cot",
    )
    assert answer == ""
    assert flags["valid_output_schema"] is False
