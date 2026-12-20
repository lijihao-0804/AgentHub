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
    assert flags["failure_reason"] == "missing_keys:cited_chunk_ids,evidence_chain"


def test_cot_parser_strips_markdown_fence() -> None:
    fenced = (
        "```json\n"
        '{"evidence_chain":["Fact A."],"answer":"Paris",'
        '"unanswerable":false,"cited_chunk_ids":["c1"]}\n'
        "```"
    )
    answer, flags = _answer({"finish_reason": "stop", "content": fenced}, "R6b_cot")
    assert answer == "Paris"
    assert flags["valid_output_schema"] is True
    assert flags["stripped_fence"] is True


def test_apply_cot_prompt_replaces_qa_system_message_without_conflict() -> None:
    from benchmarks.experiments.e4_rag_e2e.highhop.wave7b_cot import apply_cot_prompt_to_messages

    msgs = [
        {"role": "system", "content": "Runtime policy: only use listed tools."},
        {
            "role": "system",
            "content": (
                "Return exactly this JSON object with no other keys:\n"
                '{"answer":"short answer", "unanswerable":false, "cited_chunk_ids":["source ID"]}'
            ),
        },
        {"role": "user", "content": "Who is X?"},
    ]
    out = apply_cot_prompt_to_messages(msgs)
    assert out[0]["content"] == msgs[0]["content"]
    assert "evidence_chain" in out[1]["content"]
    assert out[1]["content"].count("Return exactly this JSON object") == 1
